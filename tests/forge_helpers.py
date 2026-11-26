"""Helpers for the Forge tests: a git checkout made of plain files.

No test here runs git. Which commit a checkout is at is written in two or
three small text files, and these helpers write them the way git does.
"""

from __future__ import annotations

from pathlib import Path

COMMIT = "a5288e4e87a593702a0efe596ad27beabfd9a3ce"
OTHER_COMMIT = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c"


def make_checkout(
    root: Path,
    *,
    commit: str = COMMIT,
    branch: str = "main",
    packed: bool = False,
) -> Path:
    """A checkout with its own ``.git`` directory, at ``commit`` on
    ``branch`` (``""``: the commit is checked out directly). ``packed``:
    the branch is in ``packed-refs`` and has no file of its own."""
    git = root / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    set_head(git, commit=commit, branch=branch, packed=packed)
    return root


def set_head(
    git: Path, *, commit: str = COMMIT, branch: str = "main", packed: bool = False
) -> None:
    if not branch:
        (git / "HEAD").write_text(f"{commit}\n", encoding="utf-8")
        return
    (git / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    if packed:
        (git / "packed-refs").write_text(
            "# pack-refs with: peeled fully-peeled sorted \n"
            f"{OTHER_COMMIT} refs/heads/another\n"
            f"{commit} refs/heads/{branch}\n"
            f"{OTHER_COMMIT} refs/tags/v1\n"
            f"^{OTHER_COMMIT}\n",
            encoding="utf-8",
        )
        return
    ref = git.joinpath("refs", "heads", *branch.split("/"))
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(f"{commit}\n", encoding="utf-8")


def make_worktree(main: Path, root: Path, *, commit: str = COMMIT, branch: str = "work") -> Path:
    """A second checkout of the repository at ``main``, as ``git worktree
    add`` makes one: ``.git`` is a file that names a directory under the
    main repository's ``.git``, and the branch is stored in the main one."""
    private = main / ".git" / "worktrees" / root.name
    private.mkdir(parents=True)
    root.mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {private}\n", encoding="utf-8")
    (private / "commondir").write_text("../..\n", encoding="utf-8")
    (private / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    (main / ".git" / "refs" / "heads" / branch).write_text(f"{commit}\n", encoding="utf-8")
    return root
