"""The child side of the plugin host, and the protocol both sides speak (ADR-0019).

This file is two things, and it is written so that it can be both:

* **A script.** :mod:`vanthor.plugins.host_process` starts
  ``python -I -S -B -X utf8 host_child.py`` and talks to it over the
  child's stdin and stdout. The interpreter is isolated (``-I``: no
  ``PYTHON*`` variable is read, no user site, the script's directory is not
  on the import path) and has no site-packages (``-S``), so at the top of
  this file only the standard library can be imported. The first frame the
  parent sends says where VANTHOR and its dependencies are. Everything from
  VANTHOR is imported after that, inside the functions that need it.
* **A module.** The parent imports the framing functions and the limits
  from here, so the protocol has one definition.

**The protocol.** A frame is a 4-byte big-endian length followed by that many
bytes of UTF-8 JSON, and the JSON is always one object with a string
``type``. Nothing else crosses the pipe: no pickle, no code, no file
descriptors. JSON is parsed strictly (``NaN`` and a key that appears twice
are refused), and every read has a size limit that is checked on the length
*before* the bytes are read. Every limit is in **bytes of the encoded
frame**, because that is what the pipe carries and what the other side
compares: a count of characters says little about a text that is not ASCII.

::

    parent -> child   hello   {protocol, path}
    parent -> child   load    {plugin, module, directory, manifest, config,
                               approved_code_digest, files, sources}
    child  -> parent  ready   {tools: [...]}   or   failed {stage, error, message, detail}
    parent -> child   call    {id, tool, arguments, context, secrets}
    child  -> parent  result  {id, ok, content}   or   {id, ok: false, code, message}
    parent -> child   exit    {}

**What the child is.** One process for one plugin of one workspace. It
imports the plugin from the bytes it was sent, after computing their digest
itself and comparing it with the approved one, so the code that runs here is
the code a person approved even though this process never asked the disk for
it. It holds no policy, no registry of other plugins, no audit log and no
API key: it is only where a handler executes.

**What the child is not.** A sandbox. The plugin's code runs here with the
operating-system account's full rights. See the ADR.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import os
import queue
import signal
import struct
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import IO, Any, BinaryIO, NoReturn

PROTOCOL_VERSION = 1
# What the parent will read from a child in one frame. A child is untrusted:
# this is the limit that protects the harness's memory.
MAX_FRAME_FROM_CHILD = 1024 * 1024
# A tool's result is sent whole, not cut: the parent removes the run's
# secrets from the complete text and only then cuts it to size, and a result
# cut here could end in half a secret that nothing would recognise. The same
# goes for the message of an error: it is never cut here either. So an
# answer has to fit in a frame, and one that does not is an error
# (``result_too_large``), never a silent cut.
#
# This number of characters is a first, cheap refusal with a plain message.
# It is not the guarantee: the guarantee is that the encoded frame is
# measured in bytes before it is written (``_reply_frame``). A character of
# the result costs between one and four bytes in the frame, and a quote or
# a backslash costs two, so a result under this count can still be too
# large, and is then refused by the measurement.
MAX_RESULT_CHARS_IN_FRAME = MAX_FRAME_FROM_CHILD // 4
# What a child will read from its parent for one call.
MAX_CALL_FRAME = 1024 * 1024
# The load frame carries the plugin's source, base64-encoded. A plugin
# package is at most 64 MB (plugins/loader.py), which is 86 MB in base64.
MAX_LOAD_FRAME = 96 * 1024 * 1024
# For text that is shown to a person and that no secret can be in: a load
# failure (no secret is handed out before a call) and the child's stderr.
# It is NOT applied to the message of a failed call. That message can hold
# a secret the call was handed, the runtime removes secrets from the whole
# text, and a message cut first could end in half of one.
MAX_ERROR_CHARS = 2000
_HEADER = struct.Struct(">I")

Message = dict[str, Any]
Receive = Callable[[], Message | None]


class ProtocolError(Exception):
    """What arrived on the pipe is not a frame of this protocol."""


def _no_constant(name: str) -> NoReturn:
    raise ProtocolError(f"{name} is not a JSON value")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ProtocolError("a key appears twice in one object")
        seen[key] = value
    return seen


def strict_loads(text: str | bytes) -> Any:
    """JSON, and only JSON: no ``NaN``, no ``Infinity``, no repeated key."""
    try:
        return json.loads(text, parse_constant=_no_constant, object_pairs_hook=_no_duplicates)
    except ProtocolError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ProtocolError(f"not JSON ({type(exc).__name__})") from exc


def _json_bytes(message: Mapping[str, Any]) -> bytes:
    """``message`` as UTF-8 JSON, in as few bytes as JSON allows.

    Text is written as itself and not as ``\\uXXXX`` escapes: a Chinese
    character is three bytes and not six, so a frame's byte limit is about
    as generous to every language. The one text UTF-8 can't carry is half
    of a surrogate pair on its own (a model's arguments can hold one, and so
    can a file name the operating system could not decode). A message with
    one is written the old way, all ASCII, which a reader takes just the same.
    """
    try:
        return json.dumps(
            message, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(message, allow_nan=False, separators=(",", ":")).encode("ascii")


def encode_frame(message: Mapping[str, Any], *, limit: int) -> bytes:
    """One frame holding ``message``. Refuses what the other side would refuse.

    ``limit`` is in bytes of the encoded body, measured here.
    """
    try:
        body = _json_bytes(message)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProtocolError(f"the message can't be written as JSON ({type(exc).__name__})") from exc
    if len(body) > limit:
        raise ProtocolError(f"the message is larger than {limit} bytes")
    return _HEADER.pack(len(body)) + body


def write_frame(stream: IO[bytes], message: Mapping[str, Any], *, limit: int) -> None:
    stream.write(encode_frame(message, limit=limit))
    stream.flush()


def _read_exactly(stream: IO[bytes], count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(stream: IO[bytes], *, limit: int) -> Message | None:
    """The next frame, or None when the stream ended cleanly between frames.

    The length is compared with ``limit`` before a byte of the body is read,
    so a peer that announces four gigabytes costs four bytes.
    """
    header = _read_exactly(stream, _HEADER.size)
    if not header:
        return None
    if len(header) != _HEADER.size:
        raise ProtocolError("the stream ended inside a frame header")
    (length,) = _HEADER.unpack(header)
    if length > limit:
        raise ProtocolError(f"a frame of {length} bytes is larger than the {limit} allowed")
    body = _read_exactly(stream, length)
    if len(body) != length:
        raise ProtocolError("the stream ended inside a frame")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("a frame is not UTF-8") from exc
    message = strict_loads(text)
    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        raise ProtocolError("a frame is not an object with a type")
    return message


# ================================================================ the child
def serve(receive: Receive, outgoing: BinaryIO) -> int:
    """Load one plugin and answer calls to its tools until told to stop.

    ``receive`` returns the parent's next message, or None when there will be
    no more. Returns the process's exit code.
    """
    from vanthor.core.errors import PluginError

    def send(message: Message) -> None:
        write_frame(outgoing, message, limit=MAX_FRAME_FROM_CHILD)

    def failed(message: str, detail: str = "") -> int:
        # Cut, unlike a call's error: no secret has been handed out yet.
        send(
            {
                "type": "failed",
                "message": message[:MAX_ERROR_CHARS],
                "detail": detail[:MAX_ERROR_CHARS],
            }
        )
        return 1

    request = receive()
    if request is None or request.get("type") != "load":
        return 2
    try:
        tools = _load(request)
    except PluginError as exc:
        return failed(exc.message, exc.detail)
    try:
        ready = encode_frame(
            {"type": "ready", "tools": [_describe(tool) for tool in tools]},
            limit=MAX_FRAME_FROM_CHILD,
        )
    except ProtocolError:
        # Said, not died of: the parent would only see a child that ended.
        return failed("the plugin's tools can't be described in one frame")
    outgoing.write(ready)
    outgoing.flush()
    by_name = {tool.name: tool for tool in tools}
    loops: list[asyncio.AbstractEventLoop] = []
    try:
        while True:
            message = receive()
            if message is None or message.get("type") == "exit":
                return 0
            if message.get("type") != "call":
                return 2
            outgoing.write(_reply_frame(_answer(by_name, message, loops)))
            outgoing.flush()
    finally:
        for loop in loops:
            loop.close()


def _load(request: Message) -> tuple[Any, ...]:
    """Import the plugin from the bytes in ``request`` and return its checked tools."""
    from vanthor.core.errors import PluginError
    from vanthor.plugins.loader import load_snapshot, rebuild_snapshot
    from vanthor.plugins.manifest import MANIFEST_FILE_NAME, parse_manifest

    try:
        module = str(request["module"])
        approved = str(request["approved_code_digest"])
        directory = Path(str(request["directory"]))
        hashes = [(str(path), str(digest)) for path, digest in request["files"]]
        sources = {
            str(path): base64.b64decode(str(data), validate=True)
            for path, data in request["sources"].items()
        }
        config = dict(request["config"])
        manifest_bytes = sources[MANIFEST_FILE_NAME]
        manifest_digest = str(request["manifest_digest"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise PluginError("the plugin host was sent a load request it can't read") from exc
    # Nothing is taken on trust from the pipe: the digest is computed here,
    # from the bytes that are about to be compiled.
    snapshot = rebuild_snapshot(directory, hashes, sources)
    try:
        manifest = parse_manifest(manifest_bytes.decode("utf-8"), where=MANIFEST_FILE_NAME)
    except UnicodeDecodeError as exc:
        raise PluginError("the plugin manifest is not UTF-8") from exc
    if manifest.digest() != manifest_digest:
        raise PluginError(f"plugin {manifest.name}: the manifest is not the one that was approved")
    return load_snapshot(module, manifest, config, snapshot, approved_code_digest=approved)


def _describe(tool: Any) -> Message:
    """What the parent needs to offer ``tool`` to a model without having its code."""
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.spec().input_schema,
        "risk": tool.risk.value,
        "requires_approval": tool.requires_approval,
        "timeout_seconds": tool.timeout_seconds,
        "tags": sorted(tool.tags),
    }


def _answer(
    tools: Mapping[str, Any], message: Message, loops: list[asyncio.AbstractEventLoop]
) -> Message:
    """Run one call and say how it went. Never raises for anything a tool does.

    There is no timeout here on purpose. The parent holds the clock and ends
    this whole process when it runs out, which is the only way to stop a
    handler that does not want to be stopped.
    """
    from vanthor.core.errors import ToolExecutionError
    from vanthor.tools.base import SecretValue, ToolContext
    from vanthor.tools.registry import ToolRegistry, serialize_output

    call_id = message.get("id")

    def failed(code: str, text: str) -> Message:
        # The whole text, never a cut one. An error's message can hold a
        # secret this call was handed (a tool that reports "the server
        # refused token ..."), and only the runtime in the parent knows
        # which texts are secrets. It removes them from the complete
        # message and then cuts it. Cut here, a secret lying across the
        # cut would arrive as its first half, which nothing recognises.
        # What bounds the text is the frame: see ``_reply_frame``.
        return {"type": "result", "id": call_id, "ok": False, "code": code, "message": text}

    try:
        name = str(message["tool"])
        arguments = dict(message["arguments"])
        described = dict(message["context"])
        context = ToolContext(
            execution_id=str(described["execution_id"]),
            tool_call_id=str(described["tool_call_id"]),
            user_id=str(described["user_id"]),
            workspace_id=str(described["workspace_id"]),
            capabilities=frozenset(str(item) for item in described["capabilities"]),
            secrets=MappingProxyType(
                {str(key): SecretValue(str(value)) for key, value in message["secrets"].items()}
            ),
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return failed("tool_crashed", "the plugin host was sent a call it can't read")
    # The plugin's own argument model, with the harness's own wording for
    # what is wrong: the same check a built-in tool's arguments get.
    checked = ToolRegistry(tools.values()).validate(name, arguments, frozenset(tools))
    if not checked.ok or checked.tool is None or checked.arguments is None:
        return failed(checked.error_code or "invalid_arguments", checked.error or "")
    tool = checked.tool
    try:
        if inspect.iscoroutinefunction(tool.handler):
            # One event loop for the life of the process, made when the
            # first asynchronous handler needs it.
            if not loops:
                loops.append(asyncio.new_event_loop())
            output = loops[0].run_until_complete(tool.handler(checked.arguments, context))
        else:
            output = tool.handler(checked.arguments, context)
        # The complete text, never a cut one: see MAX_RESULT_CHARS_IN_FRAME.
        content = serialize_output(output)
        if len(content) > MAX_RESULT_CHARS_IN_FRAME:
            return failed(
                "result_too_large",
                f"the tool's result is larger than {MAX_RESULT_CHARS_IN_FRAME} characters",
            )
        strict_loads(content)  # NaN in a result is not JSON, whatever json.dumps says
    except ToolExecutionError as exc:
        return failed(exc.code, exc.message)
    except (Exception, SystemExit):
        return failed("tool_crashed", "the tool failed unexpectedly")
    return {"type": "result", "id": call_id, "ok": True, "content": content}


def _reply_frame(answer: Message) -> bytes:
    """The frame for one call's answer. Never raises.

    This is where an answer's size is really checked: the frame is encoded
    and its bytes are counted, which is exactly what the parent will do when
    it reads it. An answer that does not fit (a long result in a script that
    takes several bytes per character, or an error with a very long message)
    is replaced by a short ``result_too_large`` error for the same call. The
    child stays up: a tool that says too much has not crashed.
    """
    try:
        return encode_frame(answer, limit=MAX_FRAME_FROM_CHILD)
    except ProtocolError:
        return encode_frame(
            {
                "type": "result",
                "id": answer.get("id") if type(answer.get("id")) is int else 0,
                "ok": False,
                "code": "result_too_large",
                "message": "the tool's answer does not fit in a frame of "
                f"{MAX_FRAME_FROM_CHILD} bytes",
            },
            limit=MAX_FRAME_FROM_CHILD,
        )


# ================================================================ the script
def _private_channels() -> tuple[BinaryIO, BinaryIO]:
    """Move the protocol off file descriptors 0 and 1, and return it.

    A plugin that calls ``print`` or reads ``input()`` would otherwise write
    into the protocol or eat a frame. After this, descriptor 1 is the
    child's stderr (which the parent captures and caps) and descriptor 0 is
    the null device. This protects the channel from accidents. A plugin that
    goes looking for the real descriptors finds them, and all it gains is
    the ability to answer for its own tools, which it has anyway: the parent
    checks every frame.
    """
    incoming = os.fdopen(os.dup(0), "rb")
    outgoing = os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)
    sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115 - lives as long as the process
    sys.stdout = sys.stderr
    return incoming, outgoing


def _end_with_everything_started_here() -> NoReturn:
    """The parent is gone. End this process and whatever it started.

    On POSIX the child leads its own process group, so one signal to the
    group reaches the plugin's own children too. Without this a parent that
    was killed outright would leave a running tool behind.
    """
    # Asked of the platform by name and not with ``hasattr``: a type checker
    # follows ``sys.platform`` and checks each branch for the platform it
    # runs on, and it cannot follow a ``hasattr`` (Phase 1, B07). Windows
    # has no process group to signal: there this process just ends.
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            os.killpg(os.getpgrp(), signal.SIGKILL)
    os._exit(0)


def _watched(incoming: BinaryIO) -> Receive:
    """Read the parent's frames on a thread, so that the parent going away is
    noticed even while a handler is running on the main thread."""
    arrived: queue.Queue[Message] = queue.Queue()

    def pump() -> None:
        while True:
            try:
                message = read_frame(incoming, limit=MAX_CALL_FRAME)
            except (ProtocolError, OSError, ValueError):
                message = None
            if message is None:
                _end_with_everything_started_here()
            arrived.put(message)

    threading.Thread(target=pump, name="vanthor-plugin-host-input", daemon=True).start()
    return arrived.get


def main() -> int:
    incoming, outgoing = _private_channels()
    try:
        hello = read_frame(incoming, limit=MAX_CALL_FRAME)
    except (ProtocolError, OSError):
        return 2
    if (
        hello is None
        or hello.get("type") != "hello"
        or hello.get("protocol") != PROTOCOL_VERSION
        or not isinstance(hello.get("path"), list)
    ):
        return 2
    # This interpreter was started without site-packages and without any
    # path from the environment. The parent says where its own modules are,
    # and that is the whole import path of this process.
    sys.path[:] = [str(entry) for entry in hello["path"]]
    try:
        first = read_frame(incoming, limit=MAX_LOAD_FRAME)
    except (ProtocolError, OSError):
        return 2
    pending: list[Message | None] = [first]
    later = _watched(incoming)

    def receive() -> Message | None:
        return pending.pop() if pending else later()

    return serve(receive, outgoing)


if __name__ == "__main__":
    sys.exit(main())
