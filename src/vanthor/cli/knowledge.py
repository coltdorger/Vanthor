"""``vanthor knowledge``: store, inspect and delete project knowledge (ADR-0017).

``add`` is the only way text gets into the knowledge store, and it is a
command a person runs with file names they chose. The model gets no tool for
it and no way to read files. Everything here works inside the configured
scope (``VANTHOR_USER_ID`` and ``VANTHOR_WORKSPACE_ID``).

What ``add`` accepts, and why it is narrow:

* **Files the user named.** A directory is only read with ``--recursive``,
  never beyond a file-count and a total-size cap, never into hidden
  directories, and never through a symbolic link: a link inside a folder
  can point anywhere, and "add my notes folder" must not mean "add whatever
  my notes folder links to". A path that is itself a link is refused too,
  because a glob names links without the user seeing them, unless
  ``--follow-symlinks`` says the user means it.
* **Plain text and Markdown** (``.md``, ``.markdown``, ``.txt``), valid UTF-8,
  no NUL bytes or control characters, under a size cap. Anything else is
  rejected with a reason instead of being stored as garbage. What is stored
  is normalized (NFKC) and has no invisible characters left in it.
* **Checked before stored.** Every path is looked at and every file read
  before the database is opened, so a command whose paths are all refused
  creates nothing.
* **Adding a file again** replaces its chunks if its content changed (by
  SHA-256) and does nothing if it didn't.

Stored text is untrusted on its way to a terminal: every line goes through
``terminal_safe``. ``--json`` prints it exactly as stored.

``list``, ``show``, ``remove`` and ``search`` never create a database.

``knowledge proposals`` is the second way text gets in, and the only one
for a text a model wrote: :mod:`vanthor.cli.proposals` (ADR-0021, section
18). It is a person's decision per document too.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from vanthor.cli import locality
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError, EmbeddingError, StorageError
from vanthor.gateway.embeddings import OllamaEmbedder
from vanthor.memory import (
    AddOutcome,
    DocumentRecord,
    Embedder,
    KnowledgeRetriever,
    KnowledgeStore,
    RetrievalResult,
    Scope,
    SQLiteKnowledgeStore,
    chunk_text,
    clean_text,
    normalize_text,
)
from vanthor.memory.knowledge import MAX_DOCUMENT_TITLE_CHARS, MAX_SOURCE_CHARS
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
PREVIEW_CHARS = 200
TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
# What one `add --recursive` may take from the directories it is given.
DEFAULT_MAX_FILES = 200
MAX_TOTAL_BYTES = 32 * 1024 * 1024
# Line feed, tab and form feed are ordinary in text files. Any other control
# character means the file is not plain text (or carries terminal escapes).
_ALLOWED_CONTROLS = "\n\t\f"


class Rejected(Exception):
    """A path that ``add`` will not store, with the reason to show the user."""


@dataclass(frozen=True)
class Candidate:
    path: Path
    # The short name stored with the document and shown to the model.
    title: str
    # True only for a path the user named together with --follow-symlinks.
    follow_symlinks: bool = False


def add_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse._SubParsersAction[argparse.ArgumentParser]:
    """Adds ``knowledge`` and returns its actions, so that the caller can
    hang ``knowledge proposals`` (:mod:`vanthor.cli.proposals`) beside them."""
    knowledge = sub.add_parser(
        "knowledge",
        help="add, list, show, search and remove stored project knowledge, and decide "
        "about answers agents proposed for it",
    )
    actions = knowledge.add_subparsers(dest="action", required=True)

    add = actions.add_parser(
        "add", help="store text or Markdown files (re-adding a changed file replaces it)"
    )
    add.add_argument("paths", nargs="+", type=Path, metavar="PATH")
    add.add_argument(
        "--recursive",
        action="store_true",
        help="allow PATH to be a directory and add the text files under it "
        "(symbolic links and hidden directories are skipped)",
    )
    add.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=f"refuse to add more files than this in one command (default {DEFAULT_MAX_FILES})",
    )
    add.add_argument(
        "--follow-symlinks",
        action="store_true",
        help="add what a PATH that is a symbolic link points to (refused by default; links "
        "found inside a directory are always skipped)",
    )
    add.add_argument("--json", action="store_true", help="print JSON")

    listing = actions.add_parser("list", help="stored documents, most recently changed first")
    listing.add_argument("--limit", type=int, default=100, help="how many to show (default 100)")
    listing.add_argument("--json", action="store_true", help="print JSON")

    show = actions.add_parser("show", help="one document and its chunks")
    show.add_argument("document_id")
    show.add_argument("--json", action="store_true", help="print JSON, with the full text")

    remove = actions.add_parser("remove", help="delete a document, its chunks and its embeddings")
    remove.add_argument("document_id")

    search = actions.add_parser(
        "search", help="show what a run would retrieve for a question, without running anything"
    )
    search.add_argument("query")
    search.add_argument("--json", action="store_true", help="print JSON, with the full text")
    return actions


def open_store(path: Path) -> KnowledgeStore:
    """The one place the CLI chooses a knowledge storage backend."""
    return SQLiteKnowledgeStore(path)


def build_embedder(settings: Settings) -> Embedder | None:
    """The embedder the settings ask for, or None: the semantic layer is opt-in."""
    if settings.embedding_model is None:
        return None
    # A workspace marked local-only sends its text to no embedding server
    # that is not on this machine (ADR-0024, section 9.4).
    refused = locality.embedding_refusal(settings)
    if refused:
        raise StorageError(refused)
    return OllamaEmbedder(
        model=settings.embedding_model,
        base_url=settings.ollama_base_url,
        timeout_seconds=settings.embedding_timeout_seconds,
    )


def build_retriever(settings: Settings, store: KnowledgeStore) -> KnowledgeRetriever:
    return KnowledgeRetriever(
        store, embedder=build_embedder(settings), limit=settings.knowledge_top_k
    )


def run(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    path, scope = settings.database_path(), settings.scope()
    if args.action == "add" and args.max_files < 1:
        print("error: --max-files must be at least 1", file=err)
        return EXIT_USAGE
    if args.action == "list" and args.limit < 1:
        print("error: --limit must be at least 1", file=err)
        return EXIT_USAGE
    if args.action == "search" and not args.query.strip():
        print("error: the query must not be empty", file=err)
        return EXIT_USAGE
    try:
        if args.action == "add":
            return _add(args, settings, path, scope, out, err)
        if not path.exists():
            # Nothing has ever been stored here, and looking must not change that.
            if args.action == "list":
                _list(args, (), path, scope, out, err)
                return EXIT_OK
            if args.action == "search":
                return _search(args, settings, None, out, err)
            return _not_found(args.document_id, path, scope, err)
        store = open_store(path)
        if args.action == "list":
            _list(args, store.list_documents(scope, limit=args.limit), path, scope, out, err)
            return EXIT_OK
        if args.action == "search":
            return _search(args, settings, store, out, err)
        document_id: str = args.document_id
        if args.action == "show":
            record = store.get_document(scope, document_id)
            if record is None:
                return _not_found(document_id, path, scope, err)
            _show(args, store, record, out)
            return EXIT_OK
        # remove
        if not store.remove_document(scope, document_id):
            return _not_found(document_id, path, scope, err)
        print(terminal_safe(f"Removed document {document_id}."), file=out)
        return EXIT_OK
    except (StorageError, ConfigurationError) as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


def _not_found(document_id: str, path: Path, scope: Scope, err: TextIO) -> int:
    print(terminal_safe(f"error: no document {document_id} for {scope} in {path}"), file=err)
    return EXIT_FAILED


# ==================================================================== add
def collect(
    paths: list[Path], *, recursive: bool, max_files: int, follow_symlinks: bool = False
) -> tuple[list[Candidate], list[tuple[Path, str]]]:
    """The files ``add`` should read, and the paths it refuses, each with a reason.

    Nothing is read here. A directory that holds more files than the cap
    allows is refused as a whole: adding the first 200 files of a folder
    and silently leaving the rest would be worse than adding none.

    A path that is itself a symbolic link is refused unless
    ``follow_symlinks`` is set. A shell expands ``notes/*.md`` into names
    before this program sees them, so "a path the user named" includes every
    link a glob happened to match. Links *inside* a directory given with
    ``--recursive`` are skipped whatever the flag says.
    """
    candidates: list[Candidate] = []
    refused: list[tuple[Path, str]] = []
    for path in paths:
        try:
            if path.is_symlink() and not follow_symlinks:
                raise Rejected(
                    "is a symbolic link: name the file it points to, or pass "
                    "--follow-symlinks to add what a named link points to"
                )
            if path.is_dir():
                if not recursive:
                    raise Rejected("is a directory: pass --recursive to add the files under it")
                room = max_files - len(candidates)
                found = _walk(path, limit=room)
                if len(found) > room:
                    raise Rejected(
                        f"holds more text files than the {room} this command may still add "
                        f"(the limit is {max_files} per command): add a smaller directory or "
                        "raise --max-files"
                    )
                if not found:
                    raise Rejected("holds no .md, .markdown or .txt files")
                candidates.extend(found)
                continue
            if not path.exists():
                raise Rejected("does not exist")
            if path.suffix.lower() not in TEXT_SUFFIXES:
                raise Rejected("is not a .md, .markdown or .txt file")
            if len(candidates) + 1 > max_files:
                raise Rejected(f"is over the limit of {max_files} file(s) per command")
            candidates.append(
                Candidate(path=path, title=path.name, follow_symlinks=follow_symlinks)
            )
        except Rejected as exc:
            refused.append((path, str(exc)))
        except OSError as exc:
            refused.append((path, f"can't be read: {exc.strerror or type(exc).__name__}"))
    return candidates, refused


def _walk(root: Path, *, limit: int) -> list[Candidate]:
    """The text files under ``root``, in a fixed order, without following links.

    Stops as soon as it has found one file more than ``limit``: that is
    enough to know the directory is over the cap, and a command pointed at a
    home directory by mistake must not list all of it to say so.
    """
    found: list[Candidate] = []
    # followlinks=False: os.walk lists a linked directory but doesn't enter it.
    for directory, subdirectories, files in os.walk(root, followlinks=False):
        # Edited in place, which is how os.walk is told where not to go.
        subdirectories[:] = sorted(name for name in subdirectories if not name.startswith("."))
        for name in sorted(files):
            path = Path(directory) / name
            if (
                name.startswith(".")
                or path.suffix.lower() not in TEXT_SUFFIXES
                or path.is_symlink()
            ):
                continue
            relative = path.relative_to(root).as_posix()
            found.append(Candidate(path=path, title=f"{root.resolve().name}/{relative}"))
            if len(found) > limit:
                return found
    return found


def read_document(path: Path, *, max_bytes: int, follow_symlinks: bool = False) -> str:
    """The text of one file, or :class:`Rejected` with the reason it isn't text."""
    try:
        if path.is_symlink() and not follow_symlinks:
            # Checked again here, next to the read: the path was a plain
            # file when the command line was looked at.
            raise Rejected("is a symbolic link")
        if not stat.S_ISREG(path.stat().st_mode):
            raise Rejected("is not a regular file")
        with path.open("rb") as handle:
            # One byte more than the cap, so "too large" doesn't depend on
            # what the file system said the size was a moment ago.
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        raise Rejected(f"can't be read: {exc.strerror or type(exc).__name__}") from exc
    if len(data) > max_bytes:
        raise Rejected(f"is larger than the limit of {max_bytes} bytes")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        # A UTF-16 (or UTF-32) byte-order mark. Such a file is full of NUL
        # bytes, and "binary file" would be a baffling thing to say about
        # notes saved from a Windows editor.
        raise Rejected("is UTF-16 text, which is not supported: save it as UTF-8 and add it again")
    if b"\x00" in data:
        raise Rejected("is a binary file (it contains NUL bytes)")
    try:
        text = normalize_text(data.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise Rejected("is not valid UTF-8 text") from exc
    if any(ord(ch) < 32 and ch not in _ALLOWED_CONTROLS for ch in text) or "\x7f" in text:
        raise Rejected("contains control characters, so it is not plain text")
    # One canonical spelling and nothing invisible, before the text is
    # hashed, chunked or stored (ADR-0017, review fixes).
    text = clean_text(text)
    if not text.strip():
        raise Rejected("is empty")
    return text


@dataclass(frozen=True)
class _Prepared:
    """A file that passed every check, ready to be stored."""

    candidate: Candidate
    source: str
    text: str
    chunks: tuple[str, ...]


def _prepare(
    candidates: list[Candidate], settings: Settings, refused: list[tuple[Path, str]]
) -> list[_Prepared]:
    """Read and chunk every candidate. Touches no database."""
    prepared: list[_Prepared] = []
    total_bytes = 0
    for candidate in candidates:
        try:
            text = read_document(
                candidate.path,
                max_bytes=settings.knowledge_max_file_bytes,
                follow_symlinks=candidate.follow_symlinks,
            )
            total_bytes += len(text.encode("utf-8"))
            if total_bytes > MAX_TOTAL_BYTES:
                raise Rejected(
                    f"would take this command over its total limit of {MAX_TOTAL_BYTES} bytes"
                )
            source = str(candidate.path.resolve())
            if len(source) > MAX_SOURCE_CHARS:
                raise Rejected("has a path that is too long to store")
            chunks = chunk_text(text, max_chars=settings.knowledge_chunk_chars)
        except Rejected as exc:
            refused.append((candidate.path, str(exc)))
            continue
        prepared.append(_Prepared(candidate, source, text, chunks))
    return prepared


def _add(
    args: argparse.Namespace,
    settings: Settings,
    database: Path,
    scope: Scope,
    out: TextIO,
    err: TextIO,
) -> int:
    embedder = build_embedder(settings)
    # Everything that can be refused is refused before the database is
    # opened: a command that stores nothing must not create one.
    candidates, refused = collect(
        args.paths,
        recursive=args.recursive,
        max_files=args.max_files,
        follow_symlinks=args.follow_symlinks,
    )
    prepared = _prepare(candidates, settings, refused)
    results: list[dict[str, object]] = []
    failure: str | None = None
    if prepared:
        if not args.json:
            print(terminal_safe(f"[KNOWLEDGE] Database: {database} ({scope})"), file=err)
            if isinstance(embedder, OllamaEmbedder):
                # Said before anything is sent: embedding means the text of
                # every chunk goes to this address.
                print(
                    terminal_safe(
                        f"[KNOWLEDGE] Embedding chunks with {embedder.model} at {embedder.base_url}"
                    ),
                    file=err,
                )
        try:
            store = open_store(database)
        except (StorageError, ConfigurationError) as exc:
            failure = exc.message
            refused.extend(
                (item.candidate.path, "was not added: the database failed") for item in prepared
            )
            prepared = []
    for number, item in enumerate(prepared):
        # A storage failure ends the command, and not its report: what was
        # stored before it is still stored, and the caller is told which.
        unstored = number
        try:
            added = store.put_document(
                scope,
                source=item.source,
                title=item.candidate.title[:MAX_DOCUMENT_TITLE_CHARS],
                text=item.text,
                chunks=item.chunks,
            )
        except StorageError as exc:
            failure = exc.message
        else:
            unstored = number + 1
            try:
                warning = embed(store, scope, added.record, added.outcome, item.chunks, embedder)
            except StorageError as exc:
                # The document is stored. Its embeddings are not.
                failure = warning = exc.message
            results.append(
                _record_json(added.record)
                | {"outcome": added.outcome.value, "embedding_warning": warning}
            )
            if not args.json:
                _print_added(added.record, added.outcome, warning, out, err)
        if failure is not None:
            refused.extend(
                (later.candidate.path, "was not added: the database failed")
                for later in prepared[unstored:]
            )
            break
    if args.json:
        document = {
            "database": str(database),
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "documents": results,
            "refused": [{"path": str(path), "reason": reason} for path, reason in refused],
            "error": failure,
        }
        print(json.dumps(document, indent=2), file=out)
    else:
        for path, reason in refused:
            print(terminal_safe(f"error: {path} {reason}"), file=err)
    if failure is not None:
        print(terminal_safe(f"error: {failure}"), file=err)
    return EXIT_FAILED if refused or failure is not None else EXIT_OK


def _print_added(
    record: DocumentRecord, outcome: AddOutcome, warning: str | None, out: TextIO, err: TextIO
) -> None:
    print(
        terminal_safe(
            f"{outcome.value:<9} {record.id}  {record.chunk_count:>3} chunk(s)  {record.title}"
        ),
        file=out,
    )
    if warning is not None:
        print(
            terminal_safe(
                f"warning: {record.title} is stored without embeddings and will only "
                f"be found by lexical search: {warning}"
            ),
            file=err,
        )


def embed(
    store: KnowledgeStore,
    scope: Scope,
    record: DocumentRecord,
    outcome: AddOutcome,
    chunks: tuple[str, ...],
    embedder: Embedder | None,
) -> str | None:
    """Embed the document's chunks if they need it. Returns a warning, or None.

    A failure here doesn't undo the add. The document is stored and lexical
    search finds it. Adding the file again later retries the embedding.
    """
    if embedder is None:
        return None
    try:
        if outcome is AddOutcome.UNCHANGED:
            if store.has_vectors(scope, record.id, model=embedder.model):
                return None
            # The stored chunks, not a fresh cut: the chunk size setting may
            # have changed since, and a vector belongs to a stored chunk.
            chunks = tuple(chunk.text for chunk in store.get_chunks(scope, record.id))
        store.put_vectors(
            scope,
            record.id,
            model=embedder.model,
            vectors=embedder.embed(chunks),
            # The text these chunks were cut from. If another process has
            # replaced the document since, the vectors are not stored.
            expected_hash=record.content_hash,
        )
    except EmbeddingError as exc:
        return exc.message
    except ValueError as exc:
        return str(exc)
    return None


# ==================================================================== inspect
def _record_json(record: DocumentRecord) -> dict[str, object]:
    return {
        "id": record.id,
        "title": record.title,
        "source": record.source,
        "content_hash": record.content_hash,
        "char_count": record.char_count,
        "chunk_count": record.chunk_count,
        "created_at": record.created_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
    }


def _list(
    args: argparse.Namespace,
    records: tuple[DocumentRecord, ...],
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
            "documents": [_record_json(record) for record in records],
        }
        print(json.dumps(document, indent=2), file=out)
        return
    print(terminal_safe(f"[KNOWLEDGE] Database: {path} ({scope})"), file=err)
    if not records:
        print("No stored knowledge.", file=out)
        return
    for record in records:
        updated = record.updated_at.strftime("%Y-%m-%d %H:%M")
        line = f"{record.id:<18} {updated}  {record.chunk_count:>4} chunk(s)  {record.title}"
        print(terminal_safe(line), file=out)


def _show(
    args: argparse.Namespace, store: KnowledgeStore, record: DocumentRecord, out: TextIO
) -> None:
    chunks = store.get_chunks(record.scope, record.id)
    if args.json:
        document = _record_json(record) | {
            "chunks": [{"position": chunk.position, "text": chunk.text} for chunk in chunks]
        }
        print(json.dumps(document, indent=2), file=out)
        return
    print(terminal_safe(f"Document {record.id}: {record.title}"), file=out)
    print(terminal_safe(f"source  {record.source}"), file=out)
    print(
        f"added {record.created_at:%Y-%m-%d %H:%M} UTC, changed "
        f"{record.updated_at:%Y-%m-%d %H:%M} UTC, {record.char_count} character(s), "
        f"{record.chunk_count} chunk(s)",
        file=out,
    )
    print(f"sha256  {record.content_hash}", file=out)
    for chunk in chunks:
        print(terminal_safe(f"#{chunk.position:<3} {_preview(chunk.text)}"), file=out)


def _search(
    args: argparse.Namespace,
    settings: Settings,
    store: KnowledgeStore | None,
    out: TextIO,
    err: TextIO,
) -> int:
    scope = settings.scope()
    # With no database there is nothing to search, and looking creates none.
    result = (
        RetrievalResult()
        if store is None
        else build_retriever(settings, store).retrieve(scope, args.query)
    )
    hits, mode, degraded = result.hits, result.mode, result.degraded
    if degraded is not None and not args.json:
        print(
            terminal_safe(f"warning: semantic search unavailable, lexical only: {degraded}"),
            file=err,
        )
    if args.json:
        document = {
            "mode": mode,
            "degraded": degraded,
            "hits": [
                {
                    "document_id": hit.document_id,
                    "chunk": hit.position,
                    "title": hit.title,
                    "score": hit.score,
                    "lexical_rank": hit.lexical_rank,
                    "semantic_rank": hit.semantic_rank,
                    "text": hit.text,
                }
                for hit in hits
            ],
        }
        print(json.dumps(document, indent=2), file=out)
        return EXIT_OK
    if not hits:
        print("No stored knowledge matched.", file=out)
        return EXIT_OK
    for number, hit in enumerate(hits, start=1):
        line = (
            f"{number}. {hit.ref}  score {hit.score:.4f} ({mode})  {hit.title}: "
            f"{_preview(hit.text)}"
        )
        print(terminal_safe(line), file=out)
    return EXIT_OK


def _preview(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= PREVIEW_CHARS else flat[: PREVIEW_CHARS - 3] + "..."
