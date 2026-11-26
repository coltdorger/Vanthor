"""The emergency stop file, and ``vanthor stop`` (ADR-0018, slice 2).

Ctrl-C stops the run in the terminal you are looking at. The stop file is
for every other run: one in the background, one started by a script or a
scheduler, one in another terminal. **While anything exists at the stop
file's path, no run starts, and every running one ends as ``cancelled``
before its next model call or tool call.**

The path is ``STOP`` next to the database (``VANTHOR_STOP_FILE`` overrides
it), so it covers every workspace that shares that data directory. That is
deliberate: an emergency stop that has to be told which workspace is meant
is not one. Creating the file needs no VANTHOR at all (``touch``, ``New-Item``,
a file manager), and ``vanthor stop`` does it for you.

What it is, and is not:

* It is checked *between* steps. A model call that is already on its way is
  not interrupted by it, and is over within the provider timeout. Ctrl-C is
  what interrupts.
* **A check that can't be made counts as a stop.** If the path can't be
  looked at (a permission problem, a broken mount), runs do not go on as if
  nobody had asked.
* It is a file. Anyone who can write the data directory can stop your runs,
  and anyone who can delete in it can let them go on. That is the OS account
  again, like everything else in this slice.
* Nothing a model produces reaches it: no tool creates or removes it, and
  the runtime only ever asks whether it is there.

It is in ``cli`` because it looks at a file. The runtime is handed a function
to ask.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from vanthor.cli import security
from vanthor.config.settings import Settings
from vanthor.observability.events import terminal_safe

EXIT_OK, EXIT_FAILED = 0, 1


def stop_reason(path: Path) -> str | None:
    """Why runs must stop, or None when nothing asks them to.

    ``lstat`` and not ``exists``: a dangling link at the path is still a
    request to stop, and a path that can't be examined is too.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        return (
            f"the stop file {path} can't be checked ({exc.strerror or type(exc).__name__}), "
            "which counts as a stop"
        )
    return f"the stop file {path} exists (remove it, or run `vanthor stop --clear`, to go on)"


def stop_check(path: Path) -> Callable[[], str | None]:
    """The question the runtime asks before every model call and tool call."""
    return lambda: stop_reason(path)


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    stop = sub.add_parser(
        "stop",
        help="stop every run that uses this data directory, and keep new ones from starting",
    )
    action = stop.add_mutually_exclusive_group()
    action.add_argument(
        "--clear", action="store_true", help="remove the stop file, so that runs can start again"
    )
    action.add_argument(
        "--status", action="store_true", help="only say whether runs are stopped (exit 1 if so)"
    )


def run(args: argparse.Namespace, settings: Settings, out: TextIO, err: TextIO) -> int:
    path = settings.stop_file_path()
    shown = terminal_safe(str(path))
    if args.status:
        reason = stop_reason(path)
        print(
            terminal_safe(f"Stopped: {reason}." if reason else f"Not stopped ({shown})."), file=out
        )
        return EXIT_FAILED if reason else EXIT_OK
    try:
        if args.clear:
            return _clear(path, shown, out, err)
        return _create(path, shown, out)
    except OSError as exc:
        print(f"error: {shown}: {terminal_safe(exc.strerror or type(exc).__name__)}", file=err)
        return EXIT_FAILED


def _create(path: Path, shown: str, out: TextIO) -> int:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        # Created, never overwritten: whatever is already there is already a stop.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"Runs are already stopped: {shown} exists.", file=out)
        return EXIT_OK
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        # For the person who finds the file later. Nothing reads it.
        handle.write(f"stopped by {security.actor()} at {datetime.now(UTC).isoformat()}\n")
    print(f"Stopped. Created {shown}.", file=out)
    print(
        "  No run starts while it exists, and running ones end before their next model or "
        "tool call.\n  `vanthor stop --clear` removes it.",
        file=out,
    )
    return EXIT_OK


def _clear(path: Path, shown: str, out: TextIO, err: TextIO) -> int:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        print(f"Runs were not stopped: there is no {shown}.", file=out)
        return EXIT_OK
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        # A directory, or something stranger. Not created by `vanthor stop`,
        # so not removed by it either.
        print(f"error: {shown} is not a file: remove it yourself to let runs go on", file=err)
        return EXIT_FAILED
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    print(f"Removed {shown}. Runs can start again.", file=out)
    return EXIT_OK
