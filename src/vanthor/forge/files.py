"""Reading and writing one file of a checkout, and nothing outside it
(ADR-0022, section 5 and section 16).

This is the part of the confinement that touches the file system. What a
path may be *spelled* like and which paths an assignment may read or write
are pure functions in :mod:`vanthor.memory.forge` (``why_not_path``,
``read_refusal``, ``write_refusal``), and every caller asks them first.
This module then makes sure that the file the path names is the file that
is opened:

* **No link is followed, anywhere on the way.** The checkout is opened as
  a directory, and each part of the path is opened *from the directory
  before it*, by its name alone, with ``O_NOFOLLOW``. A part that is a
  symbolic link is refused where it stands: nothing is resolved first and
  trusted later. Where a platform can't open relative to a directory
  (Windows), each part is looked at without following it and then opened,
  as :mod:`vanthor.forge.checkout` does, and the resolved path must still
  be inside the checkout (that check runs everywhere: it is also what
  refuses a junction).
* **Only a regular file with one name is read or written.** What was
  opened is looked at (``fstat``) before a byte is read: not a directory,
  not a FIFO, not a device, and not a file that has a second name
  somewhere else (a hard link). Writing through a second name would change
  a file outside the checkout without any link being followed.
* **A write is checked on the descriptor it writes through.** An existing
  file is opened once, read, compared with the bytes the caller expects,
  and replaced through the same descriptor. A new file is created with
  ``O_EXCL``: it must not have appeared in between.
* **Nothing is removed, renamed or moved**, and no mode is changed. A
  directory that a new file needs is created. That is all this module can
  do to a checkout besides writing a file's bytes
  (``tests/security/test_forge_paths.py`` reads the source for it).

Two honest limits. A write that fails halfway (a full disk) is put back
as far as it can be, and a file that was just created stays, possibly
short: the change set has no row for it, and a person's ``git status``
shows it. And all of this keeps the *tool* inside the checkout. It says
nothing about what a written file does when somebody runs it.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Literal

from vanthor.memory.forge import MAX_FILE_BYTES, FileRefused, is_within, names_git, why_not_path

# How many names of one directory are looked at. A directory with more is
# listed as far as this, in the order of the names, and says so.
MAX_DIRECTORY_NAMES = 5_000
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_COMMON = getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
# A directory, never through a link in the last place.
_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW | _COMMON
# For reading: never through a link, and never waiting for a writer (a
# FIFO put where a file was).
_READ_ONLY = os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | _COMMON
# An existing file, to be compared and then replaced through one descriptor.
_REPLACE = os.O_RDWR | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | _COMMON
# A new file: it must not exist, and a link in its place is not followed.
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _COMMON
_NEW_FILE_MODE = 0o644
_NEW_DIRECTORY_MODE = 0o755
# Whether this platform opens a name relative to an open directory, without
# following a link. Linux and macOS do. Where it is False the look before
# the open is what holds (see the module's first point).
BY_DESCRIPTOR = (
    _NOFOLLOW != 0
    and hasattr(os, "O_DIRECTORY")
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.listdir in os.supports_fd
)
_LINK = "a symbolic link, or something that is not a plain file or directory, is on the way"

Kind = Literal["file", "dir", "other"]


@dataclass(frozen=True)
class Entry:
    """One name in a directory of the checkout, and what it is. ``other``:
    a link, a FIFO, a device. Never followed and never opened."""

    name: str
    kind: Kind


class _Directory:
    """One open directory of the checkout: its plain path, and where the
    platform has it, the descriptor everything below is opened from."""

    def __init__(self, path: Path, descriptor: int | None) -> None:
        self.path = path
        self._descriptor = descriptor

    def close(self) -> None:
        if self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None

    def kind(self, name: str) -> Kind | None:
        """What ``name`` is here, never following it. None: nothing."""
        try:
            if self._descriptor is not None:
                mode = os.stat(name, dir_fd=self._descriptor, follow_symlinks=False).st_mode
            else:
                mode = os.lstat(self.path / name).st_mode
        except OSError:
            return None
        if stat.S_ISDIR(mode):
            return "dir"
        return "file" if stat.S_ISREG(mode) else "other"

    def open(self, name: str, flags: int, mode: int = _NEW_FILE_MODE) -> int:
        if self._descriptor is not None:
            return os.open(name, flags, mode, dir_fd=self._descriptor)
        return os.open(self.path / name, flags, mode)

    def make(self, name: str) -> None:
        if self._descriptor is not None:
            os.mkdir(name, _NEW_DIRECTORY_MODE, dir_fd=self._descriptor)
        else:
            os.mkdir(self.path / name, _NEW_DIRECTORY_MODE)

    def names(self) -> list[str]:
        return os.listdir(self.path if self._descriptor is None else self._descriptor)

    def enter(self, name: str) -> _Directory:
        """The directory ``name`` in this one. Looked at without following
        it, opened without following it, and looked at again once open."""
        if self.kind(name) != "dir":
            raise FileRefused("link", _LINK)
        if self._descriptor is None:
            return _Directory(self.path / name, None)
        try:
            descriptor = os.open(name, _DIRECTORY, dir_fd=self._descriptor)
        except OSError:
            # It was a directory a moment ago: a link was put in its place.
            raise FileRefused("link", _LINK) from None
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):  # pragma: no cover - O_DIRECTORY
            os.close(descriptor)
            raise FileRefused("link", _LINK)
        return _Directory(self.path / name, descriptor)


def _parts(path: str) -> tuple[str, ...]:
    """The parts of ``path``, or a refusal. Every public function here
    starts with this, whatever its caller already asked: the spelling
    rules and ``.git`` are not a matter of who calls."""
    problem = why_not_path(path)
    if problem is not None:
        raise FileRefused("path", f"the path {problem}")
    if names_git(path):
        raise FileRefused("git", "nothing under .git is read or written, at any depth")
    return tuple(path.split("/"))


def _open_root(root: Path, parts: tuple[str, ...]) -> _Directory:
    """The checkout itself, opened as the directory that was registered.

    ``root`` is the absolute, resolved path a registration stored. If it
    resolves to something else now, a link was put on the way to it. And
    the path below it, once resolved, must still be inside it: with the
    walk that follows this is a second lock, and where a platform has
    links ``lstat`` does not see (a junction), it is the first.
    """
    plain = os.path.normpath(str(root))
    moved = FileRefused("outside", "the checkout is not the directory that was registered any more")
    try:
        real = os.path.realpath(plain, strict=True)
    except (OSError, ValueError):
        raise moved from None
    if not os.path.isabs(plain) or os.path.normcase(real) != os.path.normcase(plain):
        raise moved
    below = os.path.realpath(os.path.join(real, *parts))
    if not is_within(PurePath(below), PurePath(real)):
        raise FileRefused("outside", "the path leads out of the checkout")
    if not BY_DESCRIPTOR:
        if not os.path.isdir(plain) or os.path.islink(plain):
            raise moved
        return _Directory(Path(plain), None)
    try:
        descriptor = os.open(plain, _DIRECTORY)
    except OSError:
        raise moved from None
    return _Directory(Path(plain), descriptor)


def _descend(root: Path, parts: tuple[str, ...], *, create: bool = False) -> _Directory | None:
    """The directory ``parts`` name below the checkout, opened part by
    part, or None when one of them is not there. ``create``: a part that
    is not there is made, as a plain directory."""
    here = _open_root(root, parts)
    try:
        for name in parts:
            if here.kind(name) is None:
                if not create:
                    here.close()
                    return None
                try:
                    here.make(name)
                except FileExistsError:
                    pass  # Made by someone else just now: looked at below.
                except OSError:
                    raise FileRefused(
                        "write_failed", "a directory for the file could not be made"
                    ) from None
            if here.kind(name) == "file":
                raise FileRefused("", "a part of that path is a file, not a directory")
            below = here.enter(name)
            here.close()
            here = below
    except BaseException:
        here.close()
        raise
    return here


def _read_all(descriptor: int, limit: int) -> bytes:
    """What an open, regular file with one name holds, at most ``limit``
    bytes. Looks at what was opened before it reads."""
    status = os.fstat(descriptor)
    if not stat.S_ISREG(status.st_mode):
        raise FileRefused("link", "that is not a regular file")
    if status.st_nlink != 1:
        raise FileRefused(
            "link", "that file has a second name (a hard link): it is not read or written"
        )
    data = b""
    while len(data) <= limit:
        chunk = os.read(descriptor, limit + 1 - len(data))
        if not chunk:
            break
        data += chunk
    if len(data) > limit:
        raise FileRefused("bound", f"the file is larger than {limit} bytes")
    return data


def read_file(root: Path, path: str, *, limit: int = MAX_FILE_BYTES) -> bytes | None:
    """The bytes of the regular file ``path`` in the checkout at ``root``,
    or None when there is no such file. Raises
    :class:`~vanthor.memory.forge.FileRefused` for everything else."""
    parts = _parts(path)
    directory = _descend(root, parts[:-1])
    if directory is None:
        return None
    try:
        kind = directory.kind(parts[-1])
        if kind is None:
            return None
        if kind == "dir":
            raise FileRefused("", "that is a directory, not a file")
        if kind != "file":
            raise FileRefused("link", _LINK)
        try:
            descriptor = directory.open(parts[-1], _READ_ONLY)
        except OSError:
            raise FileRefused("link", "the file can't be opened as a plain file") from None
        try:
            return _read_all(descriptor, limit)
        except OSError:
            raise FileRefused("", "the file can't be read") from None
        finally:
            os.close(descriptor)
    finally:
        directory.close()


def list_directory(root: Path, path: str) -> tuple[tuple[Entry, ...], bool]:
    """The names in the directory ``path`` of the checkout (``""``: the
    checkout itself), sorted, with what each is, and whether there were
    more than :data:`MAX_DIRECTORY_NAMES`. ``.git`` is never among them.
    Raises :class:`~vanthor.memory.forge.FileRefused` when that is not a
    directory reached through directories alone."""
    parts = _parts(path) if path else ()
    directory = _descend(root, parts)
    if directory is None:
        raise FileRefused("", "there is no such directory")
    try:
        try:
            names = sorted(directory.names())
        except OSError:
            raise FileRefused("", "the directory can't be read") from None
        entries = []
        for name in names[:MAX_DIRECTORY_NAMES]:
            if name.casefold() == ".git":
                continue
            entries.append(Entry(name=name, kind=directory.kind(name) or "other"))
        return tuple(entries), len(names) > MAX_DIRECTORY_NAMES
    finally:
        directory.close()


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]
    os.fsync(descriptor)


def write_file(root: Path, path: str, data: bytes, *, expected: bytes | None) -> None:
    """Make the file ``path`` in the checkout at ``root`` hold ``data``.

    ``expected`` is what the file must hold now, or None for a file that
    must not exist. Either is checked on the descriptor the write goes
    through: an existing file is opened once, read, compared, and replaced
    in place. A new file is created exclusively, with the directories it
    needs (and only a new file has directories made for it). Raises
    :class:`~vanthor.memory.forge.FileRefused`, and has then changed
    nothing it could put back.
    """
    if len(data) > MAX_FILE_BYTES:
        raise FileRefused("bound", f"a file is at most {MAX_FILE_BYTES} bytes")
    parts = _parts(path)
    changed = FileRefused(
        "hash_mismatch", "the file is not what it was a moment ago: nothing was written"
    )
    # Directories are made only for a file that is to be created. A file
    # that is expected to be there has its directory already: if it has
    # not, the write is refused and has made nothing.
    directory = _descend(root, parts[:-1], create=expected is None)
    if directory is None:
        raise changed
    try:
        kind = directory.kind(parts[-1])
        if kind not in {None, "file"}:
            raise FileRefused("link", _LINK)
        if (kind is None) != (expected is None):
            raise changed
        try:
            descriptor = directory.open(parts[-1], _CREATE if expected is None else _REPLACE)
        except FileExistsError:
            raise changed from None
        except OSError:
            raise FileRefused("write_failed", "the file can't be opened for writing") from None
        try:
            if expected is not None:
                if _read_all(descriptor, MAX_FILE_BYTES) != expected:
                    raise changed
                os.lseek(descriptor, 0, os.SEEK_SET)
                os.ftruncate(descriptor, 0)
            elif not stat.S_ISREG(os.fstat(descriptor).st_mode):  # pragma: no cover - O_EXCL
                raise FileRefused("link", _LINK)
            try:
                _write_all(descriptor, data)
            except OSError:
                if expected is not None:
                    _put_back(descriptor, expected)
                raise
        except OSError:
            raise FileRefused("write_failed", "the file could not be written") from None
        finally:
            os.close(descriptor)
    finally:
        directory.close()


def _put_back(descriptor: int, expected: bytes) -> None:
    """After a write that failed: the bytes the file held, as far as they
    can be written back. Whatever this can't do, the caller's error says
    that the write failed, and the change set has no row for it."""
    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.ftruncate(descriptor, 0)
        _write_all(descriptor, expected)
    except OSError:
        pass
