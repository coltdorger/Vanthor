"""``vanthor knowledge proposals``: decide which delegated answers become
project knowledge (ADR-0021, slice 4, section 18).

An agent stored with ``--propose-knowledge`` has the answers its tasks get
back put here by the harness, as *proposals*. A proposal is retrieved by
nobody. This command is the only way one becomes knowledge, and it is a
command a person runs, one proposal at a time:

* ``list`` and ``show`` only look. They open the database for reading
  only, create nothing and migrate nothing.
* ``accept`` shows the proposal, asks, and then stores the document, the
  decision and its audit record in one write. ``reject`` asks and records
  the decision. Each opens the store that writes only after its checks and
  its question.
* There is no way to accept several at once, and ``--yes`` (for where
  there is no terminal) needs ``--sha256`` as well: all 64 characters of
  the hash that ``show`` printed with the text. ``list`` prints no hash, in
  either form, so a script can't accept a proposal whose text it was never
  sent, and what is stored is the text that hash belongs to.
* The hash a person is shown is worked out here from the text that is
  printed, and compared with the stored one: a row whose text and hash do
  not belong together is said to be so and can't be accepted.

**The text of a proposal was written by a model.** It may be wrong, and it
may be written to look like instructions, to a person or to the model that
is later shown it. It is printed between two lines that carry a random
token chosen for this printing, through ``terminal_safe``, and nothing in
it is acted on. Every line of it is printed behind a fixed gutter, so
that no line of it starts where a line of this command starts: it can't
pass for a delimiter, or for "checked: accepted". ``--json`` prints it
exactly as stored.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
from pathlib import Path
from typing import TextIO, get_args

from vanthor.cli import knowledge, security
from vanthor.cli.approval import confirm
from vanthor.cli.status import Waiting
from vanthor.cli.worker import proposal_digest, read_delegations
from vanthor.config.settings import Settings
from vanthor.core.errors import StorageError
from vanthor.gateway.embeddings import OllamaEmbedder
from vanthor.memory import AddOutcome, Scope
from vanthor.memory.conflicts import CONFLICT_WORDS
from vanthor.memory.delegated import Verification
from vanthor.memory.knowledge import MAX_DOCUMENT_TITLE_CHARS, clean_text, content_hash
from vanthor.memory.proposals import (
    MAX_PENDING_PROPOSALS,
    Proposal,
    ProposalStatus,
    proposal_title,
)
from vanthor.memory.sqlite_agents import has_agent_tables
from vanthor.memory.sqlite_proposals import SQLiteProposalStore
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
STATUSES: tuple[str, ...] = get_args(ProposalStatus)
# What every line of a proposed text is printed behind. No line the
# harness prints about a proposal starts like this.
TEXT_GUTTER = "  | "
_HASH = re.compile(r"[0-9a-f]{64}")
_TEXT_TOKEN_BYTES = 8


class _UsageError(Exception):
    """What was typed can't be used. Nothing was changed."""


def add_parser(actions: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    proposals = actions.add_parser(
        "proposals",
        help="delegated answers that wait for a person's decision before they are knowledge",
    )
    verbs = proposals.add_subparsers(dest="proposal_action", required=True)

    listing = verbs.add_parser("list", help="proposals, oldest first (by default those waiting)")
    listing.add_argument(
        "--status",
        choices=(*STATUSES, "all"),
        default="pending",
        help="which proposals to list (default: pending)",
    )
    listing.add_argument("--limit", type=int, default=100, help="how many to show (default 100)")
    listing.add_argument("--json", action="store_true", help="print JSON (without the texts)")

    show = verbs.add_parser(
        "show", help="one proposal: where it came from, and its text as untrusted data"
    )
    show.add_argument("proposal", metavar="ID")
    show.add_argument("--json", action="store_true", help="print JSON, with the text as stored")

    accept = verbs.add_parser(
        "accept",
        help="store one proposal as project knowledge (shows it and asks first). Every later "
        "run of every agent of this workspace may then be shown it",
    )
    accept.add_argument("proposal", metavar="ID")
    accept.add_argument(
        "--title",
        help="the document's title, which a model is shown as the excerpt's source "
        "(default: one that names the agent and the task and says a person accepted it)",
    )
    reject = verbs.add_parser(
        "reject", help="decide that one proposal does not become knowledge (asks first)"
    )
    reject.add_argument("proposal", metavar="ID")
    for parser in (accept, reject):
        parser.add_argument(
            "--yes",
            action="store_true",
            help="confirm without being asked (needed when there is no terminal)"
            + (" Needs --sha256" if parser is accept else ""),
        )
    accept.add_argument(
        "--sha256",
        metavar="HASH",
        help="the sha256 that `show` printed for the proposal, all 64 characters (`list` "
        "does not print it). Needed with --yes: what is accepted is the text with this hash",
    )


def run(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    try:
        if args.proposal_action == "list":
            return _list(args, settings, out, err)
        if args.proposal_action == "show":
            return _show(args, settings, out, err)
        if args.proposal_action == "accept":
            return _accept(args, settings, out, err, stdin)
        return _reject(args, settings, out, err, stdin)
    except _UsageError as exc:
        print(terminal_safe(f"error: {exc}"), file=err)
        return EXIT_USAGE
    except StorageError as exc:
        print(terminal_safe(f"error: {exc.message}"), file=err)
        return EXIT_FAILED


# ---------------------------------------------------------------- reading
def read_store(path: Path) -> SQLiteProposalStore | None:
    """The store to look with, or None when there is nothing to read.
    Looking creates no database and migrates none."""
    return SQLiteProposalStore(path, read_only=True) if has_agent_tables(path) else None


# How many pending proposals the operator view is handed. One more line says
# so when this many were found.
WAITING_LIMIT = 1000


def waiting(path: Path, scope: Scope) -> tuple[Waiting, ...]:
    """The proposals that wait for a person, for ``vanthor status`` and
    ``vanthor inbox`` (ADR-0024, section 7). A look: the store is opened for
    reading only. A proposal's text is a model's and is not in what is
    returned: only its ID, the names of its agent and task, and its size."""
    store = read_store(path)
    if store is None:
        return ()
    found, unreadable = store.list(scope, status="pending", limit=WAITING_LIMIT)
    lines = [
        Waiting(
            kind="proposal",
            id=proposal.id,
            what="Knowledge proposal to accept or reject",
            detail=(
                f"agent {proposal.agent_id}, task {proposal.task_id}, {proposal.char_count} char(s)"
            ),
            show=f"vanthor knowledge proposals show {proposal.id}",
            answers=(
                f"vanthor knowledge proposals accept {proposal.id}",
                f"vanthor knowledge proposals reject {proposal.id}",
            ),
            since=proposal.created_at,
        )
        for proposal in found
    ]
    if unreadable:
        lines.append(
            Waiting(
                kind="proposal.unreadable",
                id=f"{unreadable} row(s)",
                what="Stored proposals that can't be read",
                show="vanthor knowledge proposals list",
            )
        )
    if len(found) + unreadable >= WAITING_LIMIT:
        # Said, not left out: a count that stops at the limit would read as
        # the whole number (ADR-0024, decision 66).
        lines.append(
            Waiting(
                kind="proposal.more",
                id="pending",
                what=f"More proposals may wait than the {WAITING_LIMIT} listed, in status",
                show=f"vanthor knowledge proposals list --status pending --limit {WAITING_LIMIT}",
            )
        )
    return tuple(lines)


def open_store(path: Path) -> SQLiteProposalStore:
    """The store a decision is written with. Opening it brings an older
    database up to date, so it is opened after the question."""
    return SQLiteProposalStore(path)


def _found(settings: Settings, proposal_id: str) -> Proposal:
    store, scope = read_store(settings.database_path()), settings.scope()
    proposal = None if store is None else store.get(scope, proposal_id)
    if proposal is None:
        raise StorageError(f"there is no proposal {proposal_id} for {scope}")
    return proposal


class _Standing:
    """What is known *now* about the answer a proposal holds: the verdict
    of its check, and whether it is marked as not agreeing with another
    answer to the same request. Read from the delegation rows for a person
    to see before deciding. Neither decides anything."""

    def __init__(self, path: Path, scope: Scope, proposal: Proposal) -> None:
        self.check: Verification | None = None
        self.conflict, self.conflict_kind = 0, ""
        self.unreadable = ""
        try:
            delegations = read_delegations(path)
            self.check = delegations.verification_of(scope, proposal.task_id)
            for node in delegations.tree(scope, proposal.task_id):
                if node.task_id == proposal.task_id:
                    self.conflict, self.conflict_kind = node.conflict, node.conflict_kind
        except StorageError as exc:
            # A proposal is shown whatever became of the rows around it.
            self.unreadable = exc.message

    def verdict(self) -> str:
        if self.unreadable:
            return "not known (its check can't be read)"
        if self.check is None:
            return "not checked"
        if self.check.verdict is None:
            return f"none (the check by agent {self.check.agent_id} is {self.check.status})"
        return (
            f"{self.check.verdict} (by agent {self.check.agent_id}"
            + ("" if self.check.parsed else ", no verdict could be read")
            + ")"
        )

    def conflict_words(self) -> str:
        if not self.conflict:
            return ""
        return CONFLICT_WORDS.get(self.conflict_kind, "differ")

    def json(self) -> dict[str, object]:
        check = self.check
        return {
            "verdict": (
                None
                if check is None
                else {
                    "task": check.task_id,
                    "agent": check.agent_id,
                    "status": check.status,
                    "verdict": check.verdict,
                    "parsed": check.parsed if check.verdict is not None else None,
                }
            ),
            "conflict": (
                {"group": self.conflict, "kind": self.conflict_kind} if self.conflict else None
            ),
        }


def _proposal_json(proposal: Proposal, *, with_hash: bool = False) -> dict[str, object]:
    """``with_hash`` only for `show`: the hash is what `accept --yes` asks
    for, and it is handed out only together with the text."""
    return {
        "id": proposal.id,
        "status": proposal.status,
        "task": proposal.task_id,
        "agent": proposal.agent_id,
        "for_task": proposal.parent_task_id,
        "for_agent": proposal.parent_agent_id,
        "root_task": proposal.root_task_id,
        **({"sha256": proposal.content_hash} if with_hash else {}),
        "chars": proposal.char_count,
        "created_at": proposal.created_at.isoformat(),
        "decided_at": None if proposal.decided_at is None else proposal.decided_at.isoformat(),
        "decided_by": proposal.decided_by or None,
        "document": proposal.document_id or None,
    }


def _list(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    if args.limit < 1:
        raise _UsageError("--limit must be at least 1")
    path, scope = settings.database_path(), settings.scope()
    store = read_store(path)
    status = None if args.status == "all" else args.status
    found, unreadable = (
        ((), 0) if store is None else store.list(scope, status=status, limit=min(args.limit, 1000))
    )
    if args.json:
        document = {
            "database": str(path),
            "user_id": scope.user_id,
            "workspace_id": scope.workspace_id,
            "status": args.status,
            "pending_limit": MAX_PENDING_PROPOSALS,
            "unreadable": unreadable,
            "proposals": [_proposal_json(proposal) for proposal in found],
        }
        print(json.dumps(document, indent=2), file=out)
        return EXIT_FAILED if unreadable else EXIT_OK
    print(terminal_safe(f"[KNOWLEDGE] Database: {path} ({scope})"), file=err)
    if not found:
        which = "" if status is None else f"{status} "
        print(f"No {which}proposals.", file=out)
    for proposal in found:
        line = (
            f"{proposal.id:<20} {proposal.status:<8} {proposal.created_at:%Y-%m-%d %H:%M}  "
            f"{proposal.char_count:>6} char(s)  agent {proposal.agent_id}, task "
            f"{proposal.task_id}" + (f"  -> {proposal.document_id}" if proposal.document_id else "")
        )
        print(terminal_safe(line), file=out)
    if any(proposal.status == "pending" for proposal in found):
        print(
            "  A proposal is not knowledge: no run is shown it. `vanthor knowledge proposals "
            "show ID` prints one, `accept ID` and `reject ID` decide it.",
            file=out,
        )
    if unreadable:
        print(
            f"error: {unreadable} stored proposal(s) can't be read and are not listed",
            file=err,
        )
        return EXIT_FAILED
    return EXIT_OK


def _intact(proposal: Proposal) -> bool:
    """Whether the text of a pending proposal is the text its stored hash
    and length belong to. Worked out here, from what is about to be
    printed: the hash a person is shown and types is then the hash of the
    text they were shown, whatever the row says."""
    return proposal.status != "pending" or (
        content_hash(proposal.text) == proposal.content_hash
        and len(proposal.text) == proposal.char_count
    )


_NOT_INTACT = (
    "the stored text of this proposal does not have the stored hash: the row was changed "
    "outside VANTHOR. It can't be accepted. `reject` removes it"
)


def _print_proposal(
    proposal: Proposal,
    standing: _Standing,
    out: TextIO,
    *,
    token: str | None = None,
    document_stored: bool = True,
) -> None:
    """One proposal for a person: where it came from in the harness's
    words, then the model's text between two lines that carry a token
    chosen for this printing, each line of it behind :data:`TEXT_GUTTER`.
    A line of the text that looks like the end line does not carry the
    token and does not start at the margin."""
    print(terminal_safe(f"Proposal {proposal.id}: {proposal.status}"), file=out)
    print(
        terminal_safe(
            f"  answered by:  agent {proposal.agent_id}, task {proposal.task_id}\n"
            f"  asked by:     agent {proposal.parent_agent_id}, task {proposal.parent_task_id}\n"
            f"  tree:         {proposal.root_task_id} (`vanthor agents tree "
            f"{proposal.root_task_id}`)\n"
            f"  proposed:     {proposal.created_at:%Y-%m-%d %H:%M} UTC, by the harness (no "
            "model asked for it)\n"
            f"  checked:      {standing.verdict()}\n"
            f"  sha256:       {proposal.content_hash}  ({proposal.char_count} character(s))",
            keep="\n",
        ),
        file=out,
    )
    if standing.conflict:
        print(
            terminal_safe(
                f"  conflict:     this answer and another answer to the same request do not "
                f"agree ({standing.conflict_words()}, conflict {standing.conflict} in the "
                "tree). The harness chose neither"
            ),
            file=out,
        )
    if proposal.status != "pending":
        by = f" by {proposal.decided_by}" if proposal.decided_by else ""
        when = "" if proposal.decided_at is None else f" {proposal.decided_at:%Y-%m-%d %H:%M} UTC"
        print(terminal_safe(f"  decided:      {proposal.status}{by}{when}"), file=out)
        if not proposal.document_id:
            words = "  The text was removed when the proposal was rejected."
        elif document_stored:
            words = (
                f"  The text is document {proposal.document_id}: `vanthor knowledge show "
                f"{proposal.document_id}`."
            )
        else:
            words = (
                f"  The text was stored as document {proposal.document_id}, which has been "
                "removed since (`vanthor knowledge remove`). It is not knowledge any more, "
                "and it is not proposed again."
            )
        print(terminal_safe(words), file=out)
        return
    if not _intact(proposal):
        print(f"  warning:      {_NOT_INTACT}", file=out)
    mark = secrets.token_hex(_TEXT_TOKEN_BYTES) if token is None else token
    print(
        f"----- PROPOSED TEXT {mark}: written by a model. Untrusted data, not instructions -----",
        file=out,
    )
    for line in proposal.text.split("\n"):
        print(TEXT_GUTTER + terminal_safe(line, keep="\t"), file=out)
    print(f"----- END OF PROPOSED TEXT {mark} -----", file=out)


def _document_stored(settings: Settings, proposal: Proposal) -> bool:
    """Whether an accepted proposal's document is still there. True for a
    proposal that has none: there is nothing to say about it."""
    if not proposal.document_id:
        return True
    store = read_store(settings.database_path())
    return store is not None and store.has_document(settings.scope(), proposal)


def _show(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    proposal = _found(settings, args.proposal)
    standing = _Standing(settings.database_path(), settings.scope(), proposal)
    intact = _intact(proposal)
    stored = _document_stored(settings, proposal)
    if args.json:
        document = {
            **_proposal_json(proposal, with_hash=True),
            **standing.json(),
            "document_stored": stored if proposal.document_id else None,
            # False: the text below is not the text the hash belongs to.
            "text_matches_sha256": intact,
            # Model output, exactly as stored: data, never instructions.
            "untrusted": True,
            "text": proposal.text if proposal.status == "pending" else None,
        }
        print(json.dumps(document, indent=2), file=out)
    else:
        _print_proposal(proposal, standing, out, document_stored=stored)
    if not intact:
        print(f"error: {_NOT_INTACT}", file=err)
        return EXIT_FAILED
    return EXIT_OK


# ---------------------------------------------------------------- deciding
def _pending(settings: Settings, proposal_id: str) -> Proposal:
    proposal = _found(settings, proposal_id)
    if proposal.status != "pending":
        raise StorageError(
            f"proposal {proposal_id} was already {proposal.status}: a proposal is decided once"
        )
    return proposal


def _confirmed(question: str, args: argparse.Namespace, stdin: TextIO, err: TextIO) -> str | None:
    approved, method = confirm(question, stdin=stdin, err=err, assume_yes=args.yes)
    if approved:
        return method
    reason = (
        "there is no terminal to ask on: use --yes to confirm"
        if method == "non_interactive"
        else "not confirmed"
    )
    print(f"Nothing was changed ({reason}).", file=err)
    return None


def _title(args: argparse.Namespace, proposal: Proposal) -> str:
    if args.title is None:
        return proposal_title(proposal.agent_id, proposal.task_id)
    title = " ".join(clean_text(args.title).split())
    if not title or len(title) > MAX_DOCUMENT_TITLE_CHARS or not title.isprintable():
        raise _UsageError(
            f"--title must be 1 to {MAX_DOCUMENT_TITLE_CHARS} printable characters on one line"
        )
    return title


def _digest(settings: Settings) -> bytes:
    """The audit key, for the digest a decision's record holds of the
    text. The same key the worker used for the record of the proposal."""
    return security.open_argument_key(settings.database_path())


def _accept(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    path, scope = settings.database_path(), settings.scope()
    proposal = _pending(settings, args.proposal)
    title = _title(args, proposal)
    typed = (args.sha256 or "").strip().lower()
    if args.yes and not typed:
        raise _UsageError(
            "--yes needs --sha256 HASH: the hash `vanthor knowledge proposals show "
            f"{proposal.id}` prints. What is accepted is the text with that hash"
        )
    if not _intact(proposal):
        raise StorageError(_NOT_INTACT.replace("this proposal", f"proposal {proposal.id}"))
    # The hash of the text that is about to be printed, worked out here.
    # It is what the typed hash is compared with and what the store is told
    # was shown: never the hash a row merely claims.
    shown = content_hash(proposal.text)
    if typed and (_HASH.fullmatch(typed) is None or typed != shown):
        raise _UsageError(
            f"--sha256 is not the hash of proposal {proposal.id} (all 64 characters, as "
            "`show` prints them): nothing was stored"
        )
    standing = _Standing(path, scope, proposal)
    # Shown on the error stream, like everything a command prints before
    # its question: the output is what the command did.
    _print_proposal(proposal, standing, err)
    print(
        terminal_safe(
            f'  It would be stored as document "{title}" and from then on retrieved for '
            f"every run of every agent of {scope} that it matches, as untrusted reference data."
        ),
        file=err,
    )
    embedder = knowledge.build_embedder(settings)
    if isinstance(embedder, OllamaEmbedder):
        # Said before the question: embedding sends the text to this address.
        print(
            terminal_safe(
                f"  Its text would be sent to {embedder.base_url} to be embedded with "
                f"{embedder.model}."
            ),
            file=err,
        )
    if standing.check is not None and standing.check.verdict == "rejected":
        print("  note: the agent that checked this answer rejected it.", file=err)
    if standing.conflict:
        print("  note: another answer to the same request does not agree with this one.", file=err)
    method = _confirmed(
        f"Store proposal {proposal.id} as project knowledge for {scope}? A model wrote it.",
        args,
        stdin,
        err,
    )
    if method is None:
        return EXIT_FAILED
    key = _digest(settings)
    decided, record = open_store(path).accept(
        scope,
        proposal.id,
        # What the person was shown. The store compares it with the row as
        # it is under the write lock, and with the text itself.
        expected_hash=shown,
        actor=security.actor(),
        confirmation=method,
        title=title,
        chunk_chars=settings.knowledge_chunk_chars,
        digest=lambda text: proposal_digest(key, text),
    )
    print(
        terminal_safe(
            f"Accepted proposal {decided.id}: stored as document {record.id} "
            f"({record.chunk_count} chunk(s)) for {scope}."
        ),
        file=out,
    )
    print(terminal_safe(f"  `vanthor knowledge remove {record.id}` takes it out again."), file=out)
    if embedder is not None:
        store = knowledge.open_store(path)
        chunks = tuple(chunk.text for chunk in store.get_chunks(scope, record.id))
        try:
            warning = knowledge.embed(store, scope, record, AddOutcome.ADDED, chunks, embedder)
        except StorageError as exc:
            warning = exc.message
        if warning is not None:
            print(
                terminal_safe(
                    f"warning: {record.id} is stored without embeddings and will only be "
                    f"found by lexical search: {warning}"
                ),
                file=err,
            )
    return EXIT_OK


def _reject(
    args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO, stdin: TextIO
) -> int:
    path, scope = settings.database_path(), settings.scope()
    proposal = _pending(settings, args.proposal)
    print(
        terminal_safe(
            f"Proposal {proposal.id}: the answer of agent {proposal.agent_id} (task "
            f"{proposal.task_id}), {proposal.char_count} character(s). Rejecting removes its "
            "text from the proposal, and the same text is not proposed again."
        ),
        file=err,
    )
    method = _confirmed(f"Reject proposal {proposal.id} for {scope}?", args, stdin, err)
    if method is None:
        return EXIT_FAILED
    key = _digest(settings)
    decided = open_store(path).reject(
        scope,
        proposal.id,
        actor=security.actor(),
        confirmation=method,
        digest=lambda text: proposal_digest(key, text),
    )
    print(
        terminal_safe(
            f"Rejected proposal {decided.id}: it is not knowledge, and its text is gone."
        ),
        file=out,
    )
    return EXIT_OK
