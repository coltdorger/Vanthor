"""Writing a file a person named, for a command that hands something on
(``vanthor audit export``, ``vanthor report``).

The rules are the ones ``forge export`` has had since v0.7 (ADR-0022,
section 16): the file must be new, it is never written through a link, and
never into the directory VANTHOR keeps its own data in or into a registered
checkout. ``forge export`` keeps its own copy of these two functions: its
refusals are words of Forge's audit records, and this module is for the
commands that are not Forge's (ADR-0024, decision 121).

The bytes are written as they are handed in. A caller that wants the same
file on every platform builds its text with ``\\n`` and encodes it itself:
nothing here translates a line ending.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

from vanthor.core.errors import StorageError
from vanthor.memory.forge import is_within


class OutputRefused(StorageError):
    """A file a person named was not written. Nothing was written."""

    code = "output_refused"


def destination(typed: str, *, data_directory: Path, checkouts: Iterable[str], flag: str) -> Path:
    """Where the file a person named with ``flag`` goes: in a directory that
    exists, and never inside ``data_directory`` or one of ``checkouts``."""
    named = Path(typed).expanduser()
    if not named.name or named.name in {".", ".."}:
        raise OutputRefused(f"{flag} must name a file")
    try:
        parent = named.parent.resolve(strict=True)
    except (OSError, RuntimeError):
        raise OutputRefused(f"{flag}: there is no directory {named.parent}") from None
    target = parent / named.name
    forbidden = [data_directory, *(Path(checkout) for checkout in checkouts)]
    for root in forbidden:
        try:
            resolved = root.resolve()
        except (OSError, RuntimeError):
            resolved = root
        if is_within(target, resolved):
            raise OutputRefused(
                f"{flag}: nothing is written into the directory VANTHOR keeps its own data "
                "in, and nothing into a registered checkout. Name a file somewhere else"
            )
    return target


def write_new(target: Path, data: bytes) -> None:
    """Write ``data`` to a file that must not exist. Never follows a link
    in the last place, and never overwrites."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    # Windows has no ``O_NOFOLLOW`` and creates through a link that leads
    # nowhere, so the look comes first, everywhere.
    if os.path.islink(target):
        raise OutputRefused(f"{target} is a symbolic link: name a new file. Nothing was written")
    try:
        descriptor = os.open(target, flags, 0o600)
    except FileExistsError:
        raise OutputRefused(
            f"{target} exists already: name a new file. Nothing was written"
        ) from None
    except OSError as exc:
        raise OutputRefused(f"{target} can't be written: {exc.strerror or exc}") from None
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
    except OSError as exc:
        raise OutputRefused(
            f"{target} could not be written completely: {exc.strerror or exc}"
        ) from None
    finally:
        os.close(descriptor)


def remove_written(target: Path) -> None:
    """Take away a file this command created a moment ago, when the step it
    belongs to did not finish. Best effort: what is left is said by the
    caller's error."""
    try:
        target.unlink()
    except OSError:
        return
