"""An assignment's change set as a person is shown it: the files, and one
patch (ADR-0022, section 5 and section 16).

The rows of the change set say which files were written and what each
write left (:mod:`vanthor.memory.sqlite_forge`). This module puts them
beside the checkout as it is now and answers one question: **is what is on
disk what the rows say, and if so, what is the diff?**

* A file is part of the patch only if its bytes now have the hash its last
  row recorded. A file that was changed by anything else since (an editor,
  a ``git checkout``) is a problem, named, and nothing is exported.
* The diff starts from the text the first row of a path kept (the file
  before the assignment touched it), never from anything read later.
* Every path is asked again against the approval, with today's built-in
  lists: a row that names a path this VANTHOR would not write is a problem.
* The patch is one text, and its SHA-256 is of that text. ``forge show``
  prints both, and ``forge export`` writes the same text and can be held
  to the hash: **what was shown is what is exported.**

Files are read through :mod:`vanthor.forge.files`: no link is followed
here either. Nothing is written.
"""

from __future__ import annotations

import hashlib
import itertools
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from vanthor.forge.diff import patch
from vanthor.forge.files import read_file
from vanthor.memory.forge import (
    ABSENT,
    Approval,
    Change,
    FileRefused,
    InvalidRow,
    write_refusal,
)


@dataclass(frozen=True)
class ChangedFile:
    """One file the change set names. ``problem`` is why it can't be part
    of a patch, in the harness's words, or ``""``."""

    path: str
    created: bool
    writes: int
    # What the last row says the file holds.
    sha256: str
    size: int
    problem: str = ""
    # Whether the file is, after all its writes, what it was before them.
    unchanged: bool = False


@dataclass(frozen=True)
class ChangeSet:
    files: tuple[ChangedFile, ...]
    # Rows that could not be read. One is enough to export nothing: a row
    # nobody can read may name a file nobody was shown.
    invalid_rows: int
    writes: int
    total_bytes: int
    # The patch of every file without a problem, and its SHA-256.
    patch: str
    sha256: str

    @property
    def problems(self) -> tuple[str, ...]:
        """Why this change set can't be exported, or nothing."""
        found = [f"{file.path}: {file.problem}" for file in self.files if file.problem]
        if self.invalid_rows:
            found.append(f"{self.invalid_rows} row(s) of the change set can't be read")
        return tuple(found)


def patch_hash(text: str) -> str:
    """SHA-256 of a patch's UTF-8 bytes: the bytes ``export`` writes."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def assemble(rows: Sequence[Change | InvalidRow], approval: Approval) -> ChangeSet:
    """The change set ``rows`` describe, checked against the checkout of
    ``approval`` as it is now."""
    root = Path(approval.checkout)
    by_path: dict[str, list[Change]] = {}
    for row in rows:
        if isinstance(row, Change):
            by_path.setdefault(row.path, []).append(row)
    files: list[ChangedFile] = []
    parts: list[tuple[str, str | None, str]] = []
    for path in sorted(by_path):
        writes = sorted(by_path[path], key=lambda change: change.seq)
        first, last = writes[0], writes[-1]
        problem, current = _state(root, approval, path, writes)
        unchanged = not problem and current == first.original
        files.append(
            ChangedFile(
                path=path,
                created=first.created,
                writes=len(writes),
                sha256=last.after_sha256,
                size=last.after_bytes,
                problem=problem,
                unchanged=unchanged,
            )
        )
        if not problem and current is not None:
            parts.append((path, first.original, current))
    text = patch(parts)
    return ChangeSet(
        files=tuple(files),
        invalid_rows=sum(isinstance(row, InvalidRow) for row in rows),
        writes=sum(isinstance(row, Change) for row in rows),
        total_bytes=sum(file.size for file in files),
        patch=text,
        sha256=patch_hash(text),
    )


def _state(
    root: Path, approval: Approval, path: str, writes: list[Change]
) -> tuple[str, str | None]:
    """Why ``path`` can't be in a patch (or ``""``), and its text now."""
    first, last = writes[0], writes[-1]
    if write_refusal(approval, path) is not None:
        return "is not a path this assignment may write", None
    # The rows of one path are a chain: each starts from what the one
    # before left, and the first from the text it kept.
    if (first.original is None) != (first.before_sha256 == ABSENT) or (
        first.original is not None
        and hashlib.sha256(first.original.encode("utf-8")).hexdigest() != first.before_sha256
    ):
        return "its first row does not hold the text the file had", None
    for earlier, later in itertools.pairwise(writes):
        if later.before_sha256 != earlier.after_sha256 or later.original is not None:
            return "its rows do not follow from each other", None
    try:
        data = read_file(root, path)
    except FileRefused as exc:
        return f"can't be read now ({exc.message})", None
    if data is None:
        return "is not there any more: it was removed outside the change set", None
    if hashlib.sha256(data).hexdigest() != last.after_sha256:
        return "is not as the change set left it: it was changed outside VANTHOR", None
    try:
        return "", data.decode("utf-8")
    except UnicodeDecodeError:  # pragma: no cover - the hash matched a text
        return "is not text", None
