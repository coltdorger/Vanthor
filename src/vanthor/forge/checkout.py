"""Which commit a checkout is at, read from the files under ``.git``
(ADR-0022, section 4).

VANTHOR can't run ``git`` (no process is started from ``src/``), and it does
not need to: which commit is checked out is written in two or three small
text files. This module reads them and nothing else.

* **It only reads.** Every file is opened for reading, in binary, with a
  bound on how much is taken. Nothing under ``.git`` is created, changed or
  removed, and no lock file is made.
* **It reads fixed names.** ``.git`` (a directory, or the one-line file a
  worktree has), ``commondir``, ``HEAD``, one file under ``refs/heads/`` and
  ``packed-refs``. The only name that comes out of a file is the branch in
  ``HEAD``, and it is held to plain characters before it is used as a path.
* **Nothing it reads is passed on, except a commit and a branch.** A
  commit is 40 or 64 hexadecimal characters and a branch matches
  :data:`~vanthor.memory.forge.BRANCH_PATTERN`. A file that holds anything
  else is an error that names the file's role, never its content: the
  ``.git`` file of a checkout can point anywhere, and whatever is there
  must not end up on a terminal or in a row.
* **A link is refused**, for ``.git`` itself, for every file read, for
  every directory between the git directory and a file (``refs``,
  ``heads``, the parts of a branch's name), and for the directory a
  ``.git`` file or ``commondir`` names when it is reached through one. A
  ref that is a symbolic link is how old versions of git wrote ``HEAD``,
  and it is how a file outside the repository would be read. A file is
  opened without following a link and without waiting, and must be a
  regular file once it is open.
* **A ``.git`` file says nothing about the machine.** It can name any
  directory. Until a ``HEAD`` was read there, every way that fails is the
  same sentence, so the error does not tell apart a directory that exists
  from one that does not. ``commondir`` may only name a directory the git
  directory is in.

What it can't read is said, not guessed: a checkout with no commit yet, a
``HEAD`` on something that is not a branch, the ``reftable`` storage of
newer git. A person then checks out a commit git stores in the plain form.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from vanthor.core.errors import VanthorError
from vanthor.memory.forge import BRANCH_PATTERN, is_within

# HEAD, a ref, ``.git`` as a file and ``commondir`` are one short line each.
MAX_SMALL_FILE_BYTES = 4096
# ``packed-refs`` has a line per branch and tag of the repository.
MAX_PACKED_REFS_BYTES = 8 * 1024 * 1024
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_BRANCH = re.compile(BRANCH_PATTERN)
_HEADS = "refs/heads/"
# For reading, never through a link in the last place, and never waiting
# for a writer (a FIFO). The names a platform does not have are 0.
_READ_ONLY = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)
_NOT_LED = (
    "the .git file of the checkout does not lead to a git directory VANTHOR can read (it "
    "must name, without a link on the way, a directory with a HEAD that is a commit or a "
    "plainly named branch)"
)


class CheckoutError(VanthorError):
    """A checkout can't be used, or the commit it is at can't be read. The
    message is the harness's words: it never quotes what a file held."""

    code = "forge_checkout_error"


@dataclass(frozen=True)
class CheckedOut:
    """What a checkout is at: a commit, and the branch that names it
    (``""`` when the commit is checked out directly)."""

    commit: str
    branch: str


def checkout_root(path: Path) -> Path:
    """``path`` as a registration stores it: absolute, with links in it
    resolved, an existing directory that is a git checkout. Reads nothing
    but what kind of thing is there."""
    try:
        if path.is_symlink():
            raise CheckoutError(
                "the checkout is a symbolic link: name the directory itself, so that what "
                "is registered can't be pointed somewhere else later"
            )
        root = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise CheckoutError(f"there is no directory {path}") from None
    if not root.is_dir():
        raise CheckoutError(f"{root} is not a directory")
    if _kind(root / ".git") is None:
        raise CheckoutError(
            f"{root} is not a git checkout (it has no .git). Make one with `git worktree "
            "add` or `git clone`, for VANTHOR alone"
        )
    return root


def read_checked_out(root: Path) -> CheckedOut:
    """The commit the checkout at ``root`` is at. Raises
    :class:`CheckoutError` when that can't be read as described above."""
    git_dir, pointed = _git_dir(root)
    try:
        common = _common_dir(git_dir)
        line = (_read(git_dir, ("HEAD",), "HEAD") or "").strip()
        if not line:
            raise CheckoutError(
                "the checkout has no HEAD: it is not a git checkout VANTHOR can read"
            )
        if _COMMIT.fullmatch(line):
            return CheckedOut(commit=line, branch="")
        ref = line.removeprefix("ref: ").strip() if line.startswith("ref: ") else ""
        branch = ref.removeprefix(_HEADS) if ref.startswith(_HEADS) else ""
        if not _plain_branch(branch):
            raise CheckoutError(
                "the checkout's HEAD is not a commit and not a branch VANTHOR can read (a "
                "branch with unusual characters, or a repository that uses git's reftable "
                "storage). Check out a plainly named branch, or a commit"
            )
    except CheckoutError:
        if pointed:
            # Until a HEAD was read there, nothing says that what the .git
            # file names is a git directory at all. One sentence for every
            # way it is not: which one it was would tell whoever wrote the
            # file what exists on this machine.
            raise CheckoutError(_NOT_LED) from None
        raise
    for base in dict.fromkeys((git_dir, common)):
        loose = _read(base, tuple(ref.split("/")), "the branch's ref file", directory_is_none=True)
        if loose is not None:
            commit = loose.strip()
            if _COMMIT.fullmatch(commit) is None:
                raise CheckoutError("the branch's ref file does not hold a commit")
            return CheckedOut(commit=commit, branch=branch)
    packed = _read(common, ("packed-refs",), "packed-refs", limit=MAX_PACKED_REFS_BYTES)
    for entry in (packed or "").split("\n"):
        commit, _space, name = entry.partition(" ")
        if name.strip() == ref and not entry.startswith(("#", "^")):
            if _COMMIT.fullmatch(commit) is None:
                raise CheckoutError("packed-refs does not hold a commit for the branch")
            return CheckedOut(commit=commit, branch=branch)
    raise CheckoutError(
        f"branch {branch} of the checkout has no commit yet: an assignment starts from a commit"
    )


def _plain_branch(branch: str) -> bool:
    """Whether ``branch`` can be used as a path under ``refs/heads/``:
    plain characters, and no part that is empty, hidden or a lock file."""
    if _BRANCH.fullmatch(branch) is None or ".." in branch:
        return False
    return all(
        part and not part.startswith(".") and not part.endswith((".lock", "."))
        for part in branch.split("/")
    )


def _kind(path: Path) -> str | None:
    """``"dir"``, ``"file"``, ``"link"``, ``"other"``, or None for nothing
    there. Never follows a link."""
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return None
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISDIR(mode):
        return "dir"
    return "file" if stat.S_ISREG(mode) else "other"


def _read(
    base: Path,
    names: tuple[str, ...],
    what: str,
    *,
    limit: int = MAX_SMALL_FILE_BYTES,
    directory_is_none: bool = False,
) -> str | None:
    """The text of one regular file of at most ``limit`` bytes, ``names``
    below the directory ``base``, or None when there is no such file.
    ``what`` is how an error names it.

    Every name on the way is looked at without following it, and each but
    the last must be a directory: a link anywhere below ``base`` is
    refused, not only one in the last place. The file is then opened
    without following a link and without waiting (a FIFO put there would
    otherwise hold the command for ever), and what was opened must be a
    regular file.

    ``directory_is_none``: a directory in the last place counts as no file.
    git leaves an empty one where a branch ``a/b`` was, after ``a`` was
    packed.
    """
    path = base
    for index, name in enumerate(names):
        path = path / name
        kind = _kind(path)
        last = index == len(names) - 1
        if kind is None or (last and kind == "dir" and directory_is_none):
            return None
        if kind != ("file" if last else "dir"):
            raise CheckoutError(
                f"{what} of the checkout is not a regular file in plain directories (a link, "
                "or a directory where a file belongs): VANTHOR reads no link under .git"
            )
    try:
        descriptor = os.open(path, _READ_ONLY)
    except OSError:
        raise CheckoutError(f"{what} of the checkout can't be read") from None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CheckoutError(f"{what} of the checkout is not a regular file")
        data = b""
        while len(data) <= limit:
            chunk = os.read(descriptor, limit + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError:
        raise CheckoutError(f"{what} of the checkout can't be read") from None
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise CheckoutError(f"{what} of the checkout is larger than VANTHOR reads")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise CheckoutError(f"{what} of the checkout is not text") from None


def _directory(text: str, base: Path, what: str) -> Path:
    """The directory a one-line pointer file names, relative to ``base``
    unless it is absolute. It must be a directory reached through
    directories alone: one reached through a link is refused, like every
    other link here."""
    named = text.strip()
    problem = CheckoutError(f"{what} of the checkout does not name a directory VANTHOR reads")
    if not named or "\n" in named or "\x00" in named:
        raise problem
    plain = os.path.normpath(os.path.join(base, named))
    try:
        real = os.path.realpath(plain, strict=True)
    except (OSError, ValueError):
        raise problem from None
    target = Path(plain)
    if os.path.normcase(real) != os.path.normcase(plain) or _kind(target) != "dir":
        raise problem
    return target


def _git_dir(root: Path) -> tuple[Path, bool]:
    """The checkout's git directory, and whether a ``.git`` file named it
    (a worktree) instead of being it."""
    dot_git = root / ".git"
    kind = _kind(dot_git)
    if kind == "dir":
        return dot_git, False
    if kind == "link" or kind is None:
        raise CheckoutError(
            "the checkout has no .git of its own (none, or a symbolic link): it is not a "
            "git checkout VANTHOR reads"
        )
    # A worktree: one line that says where its part of the repository is.
    try:
        pointer = _read(root, (".git",), ".git")
        if pointer is None or not pointer.startswith("gitdir: "):
            raise CheckoutError(_NOT_LED)
        return _directory(pointer.removeprefix("gitdir: "), root, ".git"), True
    except CheckoutError:
        raise CheckoutError(_NOT_LED) from None


def _common_dir(git_dir: Path) -> Path:
    """Where the repository's shared files are: the git directory itself,
    or for a worktree the directory its ``commondir`` names. That is a
    directory the git directory is in (git writes ``../..``), and nothing
    else is taken: a ``commondir`` can't send the reader anywhere it has
    not already been."""
    pointer = _read(git_dir, ("commondir",), "commondir")
    if pointer is None:
        return git_dir
    common = _directory(pointer, git_dir, "commondir")
    if not is_within(git_dir, common):
        raise CheckoutError("commondir of the checkout does not name a directory VANTHOR reads")
    return common
