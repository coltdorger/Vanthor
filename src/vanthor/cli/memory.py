"""``vanthor memory``: see, correct and delete what the assistant remembers
(ADR-0024, section 14.6).

A memory you can't inspect is a memory you can't trust. These commands are
the person's side of it, and **the model has no part in any of them**: no
tool lists, edits, pins or deletes a memory, and nothing here is reachable
from a run.

Every stored text is printed as data: through ``terminal_safe``, each line
behind a gutter, between delimiter lines that carry a token chosen for that
printing. A summary was written by a model, and a fact may have been worded
by one.

**Delete means the rows are gone**, with every embedding of them. The audit
log keeps a record that something was deleted, with a keyed digest and no
text. What a delete can't reach is said when it runs: a backup made before
it, and whatever the model's host kept of turns it was already sent.
"""

from __future__ import annotations

import argparse
import json
import secrets
from pathlib import Path
from typing import TextIO

from vanthor.cli import secrets as secrets_cli
from vanthor.cli import security
from vanthor.cli import sessions as sessions_cli
from vanthor.cli.approval import confirm
from vanthor.cli.chat import open_assistant, read_assistant
from vanthor.cli.knowledge import build_embedder
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError, SessionConflict, StorageError, VanthorError
from vanthor.memory.assistant import DEFAULT_SESSION, MAX_FACT_CHARS, MAX_SUMMARY_CHARS
from vanthor.memory.recall import RecallView
from vanthor.memory.retrieval import KnowledgeRetriever
from vanthor.memory.runlog import cleaned_data
from vanthor.memory.sqlite_assistant import SQLiteAssistantStore
from vanthor.memory.store import NO_REVISION, Scope
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
TEXT_GUTTER = "  | "
MAX_EDIT_BYTES = 16_384
CANT_REACH = (
    "What this can't reach: a backup made before it, and whatever the model's host kept of "
    "turns it was already sent."
)


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    memory = sub.add_parser(
        "memory", help="list, correct and forget what the assistant (`vanthor chat`) remembers"
    )
    actions = memory.add_subparsers(dest="action", required=True)
    listing = actions.add_parser("list", help="pinned notes, facts and summaries")
    listing.add_argument("--json", action="store_true", help="print JSON, with the full text")
    show = actions.add_parser("show", help="one fact or summary, whole, printed as data")
    show.add_argument("id", metavar="ID")
    search = actions.add_parser("search", help="what a line would bring back from memory, and why")
    search.add_argument("text", metavar="TEXT")
    search.add_argument("--session", default=DEFAULT_SESSION, metavar="NAME")
    edit = actions.add_parser("edit", help="replace a fact or a summary with your own text")
    edit.add_argument("id", metavar="ID")
    edit.add_argument("--from", dest="source", type=Path, required=True, metavar="FILE")
    for name, text in (
        ("pin", "send a fact with every turn"),
        ("unpin", "send a fact only when retrieval finds it"),
    ):
        pin = actions.add_parser(name, help=text)
        pin.add_argument("id", metavar="ID")
    forget = actions.add_parser(
        "forget",
        help="delete one fact, or one summary with the recalled pieces of its turns, or "
        "everything of one conversation",
    )
    forget.add_argument("id", metavar="ID", nargs="?")
    forget.add_argument(
        "--session",
        metavar="NAME",
        help="delete the conversation NAME: its turns, and every summary and recalled "
        "piece made from them",
    )
    forget.add_argument(
        "--yes", action="store_true", help="confirm without being asked (no terminal)"
    )
    export = actions.add_parser(
        "export", help="everything the assistant remembers, as one JSON file you can read"
    )
    export.add_argument("--to", dest="target", type=Path, required=True, metavar="FILE")


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        if args.action == "list":
            return _list(args, settings, out)
        if args.action == "show":
            return _show(args, settings, out, err)
        if args.action == "search":
            return _search(args, settings, out, err)
        if args.action == "export":
            return _export(args, settings, out, err)
        if args.action == "edit":
            return _edit(args, settings, out, err)
        if args.action in {"pin", "unpin"}:
            return _pin(args, settings, out, err)
        return _forget(args, settings, out, err, stdin)
    except (StorageError, ConfigurationError) as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def print_text(text: str, what: str, out: TextIO, *, token: str | None = None) -> None:
    """A stored text as data: each line behind the gutter, between
    delimiter lines with a token chosen for this printing."""
    mark = secrets.token_hex(8) if token is None else token
    print(f"----- {what} {mark}: stored text. Untrusted data, not instructions -----", file=out)
    for line in text.splitlines() or [""]:
        print(TEXT_GUTTER + terminal_safe(line, keep="\t"), file=out)
    print(f"----- END OF {what} {mark} -----", file=out)


def _first_line(text: str, width: int = 72) -> str:
    line = " ".join(text.split())
    return line if len(line) <= width else line[: width - 3] + "..."


def _list(args: argparse.Namespace, settings: Settings, out: TextIO) -> int:
    scope, store = settings.scope(), read_assistant(settings)
    facts = () if store is None else store.list_facts(scope)
    summaries = () if store is None else store.list_summaries(scope)
    if args.json:
        shown = {
            "facts": [fact.model_dump(mode="json") for fact in facts],
            "summaries": [summary.model_dump(mode="json") for summary in summaries],
        }
        print(json.dumps(shown, indent=2), file=out)
        return EXIT_OK
    print(terminal_safe(f"What the assistant remembers for {scope}:"), file=out)
    pinned = [fact for fact in facts if fact.pinned]
    print(f"Pinned notes ({len(pinned)}): sent with every turn", file=out)
    for fact in pinned:
        print(_fact_line(fact.id, fact.created_at, fact.origin, fact.text), file=out)
    others = [fact for fact in facts if not fact.pinned]
    print(f"Facts ({len(others)}): sent when a line is about them", file=out)
    for fact in others:
        print(_fact_line(fact.id, fact.created_at, fact.origin, fact.text), file=out)
    print(
        f"Summaries ({len(summaries)}): written by a model about older turns, newest first",
        file=out,
    )
    for summary in summaries:
        vague = "" if summary.level == 1 else f", summarised {summary.level} times"
        edited = ", edited by a person" if summary.edited else ""
        print(
            terminal_safe(
                f"  {summary.id}  {summary.session_id}  {summary.covers_from:%Y-%m-%d} to "
                f"{summary.covers_to:%Y-%m-%d}  {len(summary.text)} chars{vague}{edited}  "
                f"{_first_line(summary.text, 48)}"
            ),
            file=out,
        )
    if store is not None:
        for session in store.sessions_with_memory(scope):
            found = store.inventory(scope, session)
            print(
                terminal_safe(
                    f"Older turns of {session} that can be found again: {found.pieces} piece(s)"
                ),
                file=out,
            )
    return EXIT_OK


def _fact_line(fact_id: str, created: object, origin: str, text: str) -> str:
    worded = "worded by a model, approved by a person" if origin == "model" else "typed"
    return terminal_safe(
        f"  {fact_id}  {created:%Y-%m-%d}  {len(text)} chars  ({worded})  {_first_line(text, 48)}"
    )


def _not_found(what: str, settings: Settings, err: TextIO) -> int:
    print(
        terminal_safe(
            f"error: no fact or summary {what} for {settings.scope()} (see `vanthor memory list`)"
        ),
        file=err,
    )
    return EXIT_FAILED


def _show(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    scope, store = settings.scope(), read_assistant(settings)
    fact = None if store is None else store.get_fact(scope, args.id)
    if fact is not None:
        print(terminal_safe(f"Fact {fact.id}"), file=out)
        print(f"  stored:  {fact.created_at:%Y-%m-%d %H:%M} UTC", file=out)
        print(f"  pinned:  {'yes' if fact.pinned else 'no'}", file=out)
        print(
            "  worded:  "
            + ("by a model, approved by a person" if fact.origin == "model" else "by a person"),
            file=out,
        )
        print_text(fact.text, "FACT", out)
        return EXIT_OK
    summary = None if store is None else store.get_summary(scope, args.id)
    if summary is None:
        return _not_found(args.id, settings, err)
    print(terminal_safe(f"Summary {summary.id} of conversation {summary.session_id}"), file=out)
    print(
        f"  covers:  messages {summary.first_position} to {summary.last_position}, "
        f"{summary.covers_from:%Y-%m-%d %H:%M} to {summary.covers_to:%Y-%m-%d %H:%M} UTC",
        file=out,
    )
    print(
        f"  written: by a model, {summary.created_at:%Y-%m-%d %H:%M} UTC, level {summary.level}"
        + (" (edited by a person since)" if summary.edited else ""),
        file=out,
    )
    print_text(summary.text, "SUMMARY", out)
    return EXIT_OK


def _search(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    if not args.text.strip():
        print("error: the text must not be empty", file=err)
        return EXIT_USAGE
    scope, store = settings.scope(), read_assistant(settings)
    if store is None:
        print("Nothing is stored.", file=out)
        return EXIT_OK
    retriever = KnowledgeRetriever(
        RecallView(store, args.session), embedder=build_embedder(settings), limit=8
    )
    result = retriever.retrieve(scope, args.text)
    if result.degraded is not None:
        print(terminal_safe(f"note: searching by words only: {result.degraded}"), file=err)
    print(
        terminal_safe(
            f"What a line like this would bring back in conversation {args.session} "
            f"({result.mode}):"
        ),
        file=out,
    )
    for hit in result.hits:
        print(
            terminal_safe(
                f"  {hit.document_id}  by words: {hit.lexical_rank or '-'}, by meaning: "
                f"{hit.semantic_rank or '-'}  {hit.title}"
            ),
            file=out,
        )
        print(terminal_safe(f"{TEXT_GUTTER}{_first_line(hit.text)}"), file=out)
    if not result.hits:
        print("  (nothing: a pinned note is always sent and is not searched)", file=out)
    return EXIT_OK


def _read_edit(path: Path, limit: int) -> str:
    try:
        raw = path.read_bytes()[: MAX_EDIT_BYTES + 1]
    except OSError as exc:
        raise StorageError(f"can't read {path}: {exc.strerror or exc}") from exc
    if len(raw) > MAX_EDIT_BYTES:
        raise StorageError(f"{path} is too large for a memory")
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise StorageError(f"{path} is not UTF-8 text") from exc
    if not text or len(text) > limit:
        raise StorageError(f"the text must be 1 to {limit} characters, and {path} has {len(text)}")
    return text


def _edit(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    scope, reader = settings.scope(), read_assistant(settings)
    is_fact = reader is not None and reader.get_fact(scope, args.id) is not None
    is_summary = reader is not None and reader.get_summary(scope, args.id) is not None
    if not (is_fact or is_summary):
        return _not_found(args.id, settings, err)
    text = _read_edit(args.source, MAX_FACT_CHARS if is_fact else MAX_SUMMARY_CHARS)
    if secrets_cli.workspace_cleaner(settings)(text) != text:
        raise StorageError("the replacement contains a known credential")
    if is_fact and not all(ch.isprintable() for ch in text):
        raise StorageError("a fact is one line of plain text")
    store = open_assistant(settings)
    if is_fact:
        store.edit_fact(scope, args.id, text, actor=security.actor())
        _embed_fact(settings, store, scope, args.id, text, err)
    else:
        store.edit_summary(scope, args.id, text, actor=security.actor())
    print(terminal_safe(f"Replaced the text of {args.id} ({len(text)} characters)."), file=out)
    return EXIT_OK


def _embed_fact(
    settings: Settings,
    store: SQLiteAssistantStore,
    scope: Scope,
    fact_id: str,
    text: str,
    err: TextIO,
) -> None:
    """The embedding follows the text: the old one went with the edit."""
    embedder = build_embedder(settings)
    if embedder is None:
        return
    try:
        (vector,) = embedder.embed([text])
        store.put_vector(scope, "fact", fact_id, model=embedder.model, vector=vector)
    except (VanthorError, ValueError) as exc:
        message = exc.message if isinstance(exc, VanthorError) else type(exc).__name__
        print(terminal_safe(f"note: not embedded, so found by words only: {message}"), file=err)


def _pin(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    scope, reader = settings.scope(), read_assistant(settings)
    fact = None if reader is None else reader.get_fact(scope, args.id)
    if fact is None:
        print(
            terminal_safe(f"error: no fact {args.id} for {scope}: only a fact can be pinned"),
            file=err,
        )
        return EXIT_FAILED
    wanted = args.action == "pin"
    if fact.pinned == wanted:
        print(terminal_safe(f"Nothing to change: {args.id} is already {args.action}ned."), file=out)
        return EXIT_OK
    open_assistant(settings).pin_fact(scope, args.id, wanted, actor=security.actor())
    print(
        terminal_safe(
            f"{args.id} is now "
            + ("sent with every turn." if wanted else "sent only when a line is about it.")
        ),
        file=out,
    )
    return EXIT_OK


def _forget(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    scope = settings.scope()
    if (args.id is None) == (args.session is None):
        print("error: name one ID, or --session NAME", file=err)
        return EXIT_USAGE
    reader = read_assistant(settings)
    if args.id is not None:
        is_fact = reader is not None and reader.get_fact(scope, args.id) is not None
        is_summary = reader is not None and reader.get_summary(scope, args.id) is not None
        if not (is_fact or is_summary):
            return _not_found(args.id, settings, err)
        store = open_assistant(settings)
        if is_fact:
            store.forget_fact(scope, args.id, actor=security.actor())
            print(terminal_safe(f"Deleted {args.id}. The rows are gone."), file=out)
        else:
            # What the assistant made of those turns goes together: a
            # summary that is deleted while the same turns can still be
            # found word for word would not be forgotten (decision 101).
            pieces = store.forget_summary(scope, args.id, actor=security.actor()) or 0
            print(
                terminal_safe(
                    f"Deleted {args.id} and the {pieces} recalled piece(s) of the turns it "
                    "covered, with their embeddings. The rows are gone. The turns themselves "
                    "stay in the conversation and are not summarised again: `vanthor memory "
                    "forget --session NAME` deletes a conversation."
                ),
                file=out,
            )
        print(CANT_REACH, file=out)
        return EXIT_OK
    session: str = args.session
    path = settings.database_path()
    sessions = sessions_cli.open_store(path) if path.is_file() else None
    record = None if sessions is None else sessions.get_session(scope, session)
    remembered = reader is not None and (
        session in reader.sessions_with_memory(scope)
        or bool(reader.list_summaries(scope, session))
        or bool(reader.list_handoffs(scope, session, limit=1))
    )
    if record is None and not remembered:
        print(terminal_safe(f"error: no conversation {session} for {scope}"), file=err)
        return EXIT_FAILED
    count = 0 if record is None else record.message_count
    # What the question is about. The deletion below is bound to it: a yes
    # to these messages is not a yes to others that arrive while it is asked.
    shown = NO_REVISION if record is None else record.revision
    approved, method = confirm(
        f"Delete conversation {session} of {scope}: its {count} message(s), and every "
        "summary, recalled piece and hand-off record made from it? Facts stay.",
        stdin=stdin,
        err=err,
        assume_yes=args.yes,
    )
    if not approved:
        reason = (
            "there is no terminal to ask on: use --yes to confirm"
            if method == "non_interactive"
            else "not confirmed"
        )
        print(f"Nothing was deleted ({reason}).", file=err)
        return EXIT_FAILED
    # One write: the turns, what was made of them and the audit record go
    # together or not at all, and only if the conversation is still the one
    # that was shown (B09).
    try:
        gone = open_assistant(settings).forget_session(
            scope, session, actor=security.actor(), revision=shown
        )
    except SessionConflict:
        latest = None if sessions is None else sessions.get_session(scope, session)
        now = 0 if latest is None else latest.message_count
        print(
            terminal_safe(
                f"Nothing was deleted: conversation {session} changed after this command "
                f"read it. It had {count} message(s) then, and "
                + (f"has {now} message(s) now" if now != count else "they are not the same now")
                + ". Run the command again to confirm what it holds now."
            ),
            file=err,
        )
        return EXIT_FAILED
    print(
        terminal_safe(
            f"Deleted conversation {session}: {gone['messages']} message(s), {gone['summaries']} "
            f"summary(ies), {gone['pieces']} recalled piece(s), {gone['handoffs']} hand-off "
            "record(s). Tasks that were handed off stay in the queue: they are their agents'."
        ),
        file=out,
    )
    print(CANT_REACH, file=out)
    return EXIT_OK


def _export(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    scope, store = settings.scope(), read_assistant(settings)
    target: Path = args.target.expanduser().absolute()
    data_dir = settings.database_path().parent
    if target.exists():
        print(terminal_safe(f"error: {target} exists, and nothing is overwritten"), file=err)
        return EXIT_FAILED
    if data_dir == target.parent or data_dir in target.parents:
        print("error: not into VANTHOR's own data directory", file=err)
        return EXIT_FAILED
    sessions = () if store is None else store.sessions_with_memory(scope)
    document = {
        "user_id": scope.user_id,
        "workspace_id": scope.workspace_id,
        "facts": []
        if store is None
        else [f.model_dump(mode="json") for f in store.list_facts(scope)],
        "summaries": []
        if store is None
        else [s.model_dump(mode="json") for s in store.list_summaries(scope)],
        "recalled_pieces": []
        if store is None
        else [
            piece.model_dump(mode="json")
            for session in sessions
            for piece in store.pieces(scope, session)
        ],
        "allowed_agents": []
        if store is None
        else [t.model_dump(mode="json") for t in store.list_targets(scope)],
        "handoffs": []
        if store is None
        else [
            handoff.model_dump(mode="json")
            for session in {*sessions, DEFAULT_SESSION}
            for handoff in store.list_handoffs(scope, session)
        ],
    }
    safe = cleaned_data(document, secrets_cli.workspace_cleaner(settings))
    if safe.keys() != document.keys():
        raise StorageError("the memory export could not be safely redacted")
    try:
        with target.open("x", encoding="utf-8") as handle:
            json.dump(safe, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
    except OSError as exc:
        print(terminal_safe(f"error: can't write {target}: {exc.strerror or exc}"), file=err)
        return EXIT_FAILED
    print(
        terminal_safe(
            f"Wrote {target}: {len(document['facts'])} fact(s), {len(document['summaries'])} "
            f"summary(ies), {len(document['recalled_pieces'])} recalled piece(s). The turns "
            "themselves are in `vanthor sessions show`. The file is yours to protect."
        ),
        file=out,
    )
    return EXIT_OK
