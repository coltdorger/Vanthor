"""``vanthor sessions``: inspect, correct and delete stored conversations (ADR-0016).

Everything here works inside the configured scope (``VANTHOR_USER_ID`` and
``VANTHOR_WORKSPACE_ID``). A session in another scope is "not found", exactly
like one that doesn't exist.

Stored text is untrusted on its way to a terminal, like live model output:
every line goes through ``terminal_safe``. ``--json`` prints it exactly as
stored, because JSON escapes control characters itself.

None of these commands creates a database. With no file there is nothing
stored, and saying so is better than leaving an empty file behind.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from vanthor.cli import secrets as secrets_cli
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.core.messages import Message
from vanthor.memory import Scope, SessionRecord, SessionStore, SQLiteSessionStore, StoredMessage
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
# One stored message on one line of `sessions show`. --json has the whole text.
PREVIEW_CHARS = 200


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    sessions = sub.add_parser(
        "sessions", help="list, show, rename, rewind and delete stored conversations"
    )
    actions = sessions.add_subparsers(dest="action", required=True)

    listing = actions.add_parser("list", help="stored sessions, most recently used first")
    listing.add_argument("--limit", type=int, default=50, help="how many to show (default 50)")
    listing.add_argument("--json", action="store_true", help="print JSON")

    show = actions.add_parser("show", help="every stored message of one session")
    show.add_argument("session_id")
    show.add_argument("--json", action="store_true", help="print JSON, with the full text")

    rename = actions.add_parser("rename", help="change a session's title")
    rename.add_argument("session_id")
    rename.add_argument("title")

    rewind = actions.add_parser(
        "rewind", help="remove the last turn(s): a turn is one run's question and answer"
    )
    rewind.add_argument("session_id")
    rewind.add_argument("--turns", type=int, default=1, help="how many turns (default 1)")

    delete = actions.add_parser("delete", help="remove a session and all its messages")
    delete.add_argument("session_id")


def open_store(path: Path, *, clean: Callable[[str], str] | None = None) -> SessionStore:
    """The one place the CLI chooses a storage backend."""
    return SQLiteSessionStore(path, clean=clean)


def run(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    path, scope = settings.database_path(), settings.scope()
    if args.action == "list" and args.limit < 1:
        print("error: --limit must be at least 1", file=err)
        return EXIT_USAGE
    if args.action == "rewind" and args.turns < 1:
        print("error: --turns must be at least 1", file=err)
        return EXIT_USAGE
    if args.action == "rename" and not args.title.strip():
        print("error: the title must not be empty", file=err)
        return EXIT_USAGE
    try:
        if not path.exists():
            # Nothing has ever been saved here, and looking must not change that.
            if args.action == "list":
                _list(args, (), path, scope, out, err)
                return EXIT_OK
            return _not_found(args.session_id, path, scope, err)
        clean = secrets_cli.workspace_cleaner(settings)
        store = open_store(path, clean=clean)
        if args.action == "list":
            _list(args, store.list_sessions(scope, limit=args.limit), path, scope, out, err)
            return EXIT_OK
        session_id: str = args.session_id
        if args.action == "show":
            record = store.get_session(scope, session_id)
            if record is None:
                return _not_found(session_id, path, scope, err)
            _show(args, record, store.load_messages(scope, session_id), out)
            return EXIT_OK
        if args.action == "rename":
            if clean(args.title) != args.title:
                print("error: session title contains a known credential", file=err)
                return EXIT_USAGE
            if not store.rename_session(scope, session_id, args.title):
                return _not_found(session_id, path, scope, err)
            print(terminal_safe(f"Renamed session {session_id}."), file=out)
            return EXIT_OK
        if args.action == "rewind":
            if store.get_session(scope, session_id) is None:
                return _not_found(session_id, path, scope, err)
            removed = store.rewind_session(scope, session_id, turns=args.turns)
            print(terminal_safe(f"Removed {removed} message(s) from {session_id}."), file=out)
            return EXIT_OK
        # delete
        if not store.delete_session(scope, session_id):
            return _not_found(session_id, path, scope, err)
        print(terminal_safe(f"Deleted session {session_id}."), file=out)
        return EXIT_OK
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def _not_found(session_id: str, path: Path, scope: Scope, err: TextIO) -> int:
    print(terminal_safe(f"error: no session {session_id} for {scope} in {path}"), file=err)
    return EXIT_FAILED


def _record_json(record: SessionRecord) -> dict[str, object]:
    return {
        "id": record.id,
        "title": record.title,
        "created_at": record.created_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
        "message_count": record.message_count,
    }


def _list(
    args: argparse.Namespace,
    records: tuple[SessionRecord, ...],
    path: Path,
    scope: Scope,
    out: TextIO,
    err: TextIO,
) -> None:
    if args.json:
        document = {
            "database": str(path),
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "sessions": [_record_json(record) for record in records],
        }
        print(json.dumps(document, indent=2), file=out)
        return
    print(terminal_safe(f"[SESSION] Database: {path} ({scope})"), file=err)
    if not records:
        print("No stored sessions.", file=out)
        return
    for record in records:
        updated = record.updated_at.strftime("%Y-%m-%d %H:%M")
        line = f"{record.id:<22} {updated}  {record.message_count:>4} msg  {record.title}"
        print(terminal_safe(line), file=out)


def _show(
    args: argparse.Namespace,
    record: SessionRecord,
    messages: tuple[StoredMessage, ...],
    out: TextIO,
) -> None:
    if args.json:
        document = _record_json(record) | {
            "messages": [
                {
                    "position": item.position,
                    "execution_id": item.execution_id,
                    "created_at": item.created_at.isoformat(),
                    **item.message.model_dump(mode="json"),
                }
                for item in messages
            ]
        }
        print(json.dumps(document, indent=2), file=out)
        return
    print(terminal_safe(f"Session {record.id}: {record.title}"), file=out)
    print(
        f"created {record.created_at:%Y-%m-%d %H:%M} UTC, updated "
        f"{record.updated_at:%Y-%m-%d %H:%M} UTC, {record.message_count} message(s)",
        file=out,
    )
    turn: str | None = None
    for item in messages:
        if item.execution_id != turn:
            turn = item.execution_id
            print(terminal_safe(f"--- turn {turn}"), file=out)
        for text in _describe(item.message):
            print(
                terminal_safe(f"#{item.position:<3} {item.message.role.value:<9} {text}"), file=out
            )


def _describe(message: Message) -> list[str]:
    """One line per thing a message carries: text, tool calls, tool results."""
    lines = [_preview(message.text)] if message.text else []
    lines += [
        _preview(f"calls {call.name} {json.dumps(call.arguments)}") for call in message.tool_calls
    ]
    lines += [
        _preview(
            f"{result.tool_name} {'failed' if result.is_error else 'returned'}: {result.content}"
        )
        for result in message.tool_results
    ]
    return lines or ["(empty)"]


def _preview(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= PREVIEW_CHARS else flat[: PREVIEW_CHARS - 3] + "..."
