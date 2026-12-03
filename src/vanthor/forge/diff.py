"""A unified diff of text files, built by the harness (ADR-0022, section 5).

The diff a person reads, the patch a person exports and (in a later slice)
the diff a reviewer is shown are all made here, from the same two texts
per file: what the file held before the assignment's first write, and what
it holds now. No model writes a diff: a model replaces a file's text or one
exact passage of it, and the harness works out what changed.

The format is the one ``git apply`` reads: a ``diff --git`` line per file,
``/dev/null`` for a file that was not there, hunks from :mod:`difflib`, and
git's marker for a last line without a line ending. Lines are split at
``\\n`` only. ``str.splitlines`` would also split at a form feed or a
carriage return, and a patch must name the lines git sees.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable

CONTEXT_LINES = 3
_NO_NEWLINE = "\\ No newline at end of file\n"
_NEW_FILE_MODE = "100644"


def _lines(text: str) -> list[str]:
    """``text`` as the lines a diff compares, each with its line ending. A
    last line without one carries git's marker: it is then a different
    line from the same words with an ending, which is what git says too."""
    if not text:
        return []
    parts = text.split("\n")
    if parts[-1] == "":
        return [part + "\n" for part in parts[:-1]]
    return [*(part + "\n" for part in parts[:-1]), parts[-1] + "\n" + _NO_NEWLINE]


def file_diff(path: str, before: str | None, after: str, *, context: int = CONTEXT_LINES) -> str:
    """The diff of one file, or ``""`` when nothing changed. ``before`` is
    None for a file that was not there. ``path`` is relative to the
    checkout and already held to the fixed spelling: nothing in it needs
    quoting."""
    if before == after:
        return ""
    header = [f"diff --git a/{path} b/{path}\n"]
    if before is None:
        header.append(f"new file mode {_NEW_FILE_MODE}\n")
    hunks = list(
        difflib.unified_diff(
            _lines(before or ""),
            _lines(after),
            fromfile="/dev/null" if before is None else f"a/{path}",
            tofile=f"b/{path}",
            n=context,
            lineterm="\n",
        )
    )
    return "".join([*header, *hunks])


def patch(files: Iterable[tuple[str, str | None, str]]) -> str:
    """One patch for several files: ``(path, before, after)`` each, in the
    order of their paths. A file that did not change adds nothing."""
    return "".join(
        file_diff(path, before, after) for path, before, after in sorted(files, key=lambda f: f[0])
    )
