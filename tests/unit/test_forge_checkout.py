"""Which commit a checkout is at, read from plain files (ADR-0022, slice 1,
section 4). No test runs git, and none needs it installed."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.forge_helpers import COMMIT, OTHER_COMMIT, make_checkout, make_worktree, set_head
from vanthor.forge.checkout import (
    MAX_SMALL_FILE_BYTES,
    CheckedOut,
    CheckoutError,
    checkout_root,
    read_checked_out,
)
from vanthor.memory.forge import is_within

SECRET = "ZQX-not-a-commit-sentinel"


def snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    """Every file under ``root``: its bytes and when it was last written."""
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# ================================================================ what it reads
def test_a_branch_with_a_ref_file_gives_its_commit(tmp_path):
    root = make_checkout(tmp_path / "repo")
    assert read_checked_out(root) == CheckedOut(commit=COMMIT, branch="main")


def test_a_branch_in_a_directory_and_a_sha256_repository(tmp_path):
    long = "ab" * 32
    root = make_checkout(tmp_path / "repo", commit=long, branch="feat/forge-1")
    assert read_checked_out(root) == CheckedOut(commit=long, branch="feat/forge-1")


def test_a_branch_that_is_only_in_packed_refs(tmp_path):
    root = make_checkout(tmp_path / "repo", packed=True)
    assert read_checked_out(root) == CheckedOut(commit=COMMIT, branch="main")


def test_a_ref_file_wins_over_packed_refs_as_in_git(tmp_path):
    root = make_checkout(tmp_path / "repo", commit=OTHER_COMMIT, packed=True)
    (root / ".git" / "refs" / "heads" / "main").write_text(f"{COMMIT}\n", encoding="utf-8")
    assert read_checked_out(root).commit == COMMIT


def test_a_commit_checked_out_directly_has_no_branch(tmp_path):
    root = make_checkout(tmp_path / "repo", branch="")
    assert read_checked_out(root) == CheckedOut(commit=COMMIT, branch="")


def test_a_worktree_is_read_through_its_git_file_and_commondir(tmp_path):
    main = make_checkout(tmp_path / "main", commit=OTHER_COMMIT)
    root = make_worktree(main, tmp_path / "forge-checkout")
    assert read_checked_out(root) == CheckedOut(commit=COMMIT, branch="work")
    # The main checkout is at its own commit.
    assert read_checked_out(main) == CheckedOut(commit=OTHER_COMMIT, branch="main")


def test_a_worktree_with_a_relative_git_file(tmp_path):
    main = make_checkout(tmp_path / "main")
    root = make_worktree(main, tmp_path / "wt")
    (root / ".git").write_text("gitdir: ../main/.git/worktrees/wt\n", encoding="utf-8")
    assert read_checked_out(root).branch == "work"


def test_reading_changes_nothing_under_git(tmp_path):
    main = make_checkout(tmp_path / "main", packed=True)
    root = make_worktree(main, tmp_path / "wt")
    before = snapshot(tmp_path)
    for _ in range(3):
        read_checked_out(root)
        read_checked_out(main)
        checkout_root(root)
    assert snapshot(tmp_path) == before
    # No lock file, no index, nothing new.
    assert sorted(before) == sorted(snapshot(tmp_path))


# ================================================================ what it refuses
@pytest.mark.parametrize(
    "head",
    [
        "",
        SECRET,
        "ref: refs/tags/v1",
        "ref: refs/heads/",
        "ref: refs/heads/../../../etc/passwd",
        "ref: refs/heads/a/../b",
        "ref: refs/heads/.hidden",
        "ref: refs/heads/a//b",
        "ref: refs/heads/main.lock",
        "ref: refs/heads/a b",
        "ref: refs/heads/.invalid",
        "ref: refs/heads/semi;colon",
        f"ref: {SECRET}",
        COMMIT[:39],
        COMMIT.upper(),
    ],
)
def test_a_head_that_is_not_a_commit_or_a_plain_branch_is_refused_without_quoting_it(
    tmp_path, head
):
    root = make_checkout(tmp_path / "repo")
    (root / ".git" / "HEAD").write_text(f"{head}\n", encoding="utf-8")
    with pytest.raises(CheckoutError) as caught:
        read_checked_out(root)
    assert SECRET not in caught.value.message and "passwd" not in caught.value.message


@pytest.mark.parametrize("content", [SECRET, "ref: refs/heads/other", COMMIT + " extra", ""])
def test_a_ref_file_that_does_not_hold_a_commit_is_refused_without_quoting_it(tmp_path, content):
    root = make_checkout(tmp_path / "repo")
    (root / ".git" / "refs" / "heads" / "main").write_text(content, encoding="utf-8")
    with pytest.raises(CheckoutError) as caught:
        read_checked_out(root)
    assert SECRET not in caught.value.message


def test_packed_refs_that_does_not_hold_a_commit_for_the_branch_is_refused(tmp_path):
    root = make_checkout(tmp_path / "repo", packed=True)
    (root / ".git" / "packed-refs").write_text(f"{SECRET} refs/heads/main\n", encoding="utf-8")
    with pytest.raises(CheckoutError) as caught:
        read_checked_out(root)
    assert SECRET not in caught.value.message


def test_a_branch_with_no_commit_yet_is_refused(tmp_path):
    root = make_checkout(tmp_path / "repo")
    (root / ".git" / "refs" / "heads" / "main").unlink()
    with pytest.raises(CheckoutError, match="no commit yet"):
        read_checked_out(root)


def test_a_file_that_is_too_large_or_not_text_is_refused(tmp_path):
    root = make_checkout(tmp_path / "repo")
    head = root / ".git" / "HEAD"
    head.write_bytes(b"ref: refs/heads/main\n" + b" " * MAX_SMALL_FILE_BYTES)
    with pytest.raises(CheckoutError, match="larger than VANTHOR reads"):
        read_checked_out(root)
    head.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(CheckoutError, match="not text"):
        read_checked_out(root)


def test_a_directory_without_git_is_not_a_checkout(tmp_path):
    (tmp_path / "plain").mkdir()
    with pytest.raises(CheckoutError, match="not a git checkout"):
        checkout_root(tmp_path / "plain")
    with pytest.raises(CheckoutError, match="no directory"):
        checkout_root(tmp_path / "missing")
    (tmp_path / "file").write_text("x", encoding="utf-8")
    with pytest.raises(CheckoutError, match="not a directory"):
        checkout_root(tmp_path / "file")
    with pytest.raises(CheckoutError):
        read_checked_out(tmp_path / "plain")


def test_a_git_file_that_names_no_directory_is_refused(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    for content in (SECRET, "gitdir: ", f"gitdir: {tmp_path / 'nowhere'}", "gitdir: a\nb"):
        (root / ".git").write_text(content, encoding="utf-8")
        with pytest.raises(CheckoutError) as caught:
            read_checked_out(root)
        assert SECRET not in caught.value.message


def _symlink(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("this platform or account can't make a symbolic link")


def test_no_link_is_followed(tmp_path):
    """The classic way out: a file under .git that is a link to something
    else. Refused for .git itself, HEAD, a ref and packed-refs, and for the
    checkout's own directory."""
    outside = tmp_path / "outside"
    outside.write_text(f"{COMMIT}\n", encoding="utf-8")

    root = make_checkout(tmp_path / "head")
    (root / ".git" / "HEAD").unlink()
    _symlink(root / ".git" / "HEAD", outside)
    with pytest.raises(CheckoutError, match="no link"):
        read_checked_out(root)

    root = make_checkout(tmp_path / "ref")
    (root / ".git" / "refs" / "heads" / "main").unlink()
    _symlink(root / ".git" / "refs" / "heads" / "main", outside)
    with pytest.raises(CheckoutError, match="no link"):
        read_checked_out(root)

    root = make_checkout(tmp_path / "packed", packed=True)
    (root / ".git" / "packed-refs").unlink()
    _symlink(root / ".git" / "packed-refs", outside)
    with pytest.raises(CheckoutError, match="no link"):
        read_checked_out(root)

    real = make_checkout(tmp_path / "real")
    linked = tmp_path / "linked"
    linked.mkdir()
    _symlink(linked / ".git", real / ".git")
    with pytest.raises(CheckoutError, match="symbolic link"):
        read_checked_out(linked)

    _symlink(tmp_path / "alias", real)
    with pytest.raises(CheckoutError, match="symbolic link"):
        checkout_root(tmp_path / "alias")


def test_checkout_root_is_absolute_and_resolved(tmp_path, monkeypatch):
    root = make_checkout(tmp_path / "repo")
    (root / "sub").mkdir()
    monkeypatch.chdir(tmp_path)
    assert checkout_root(Path("repo")) == root.resolve()
    assert checkout_root(root / "sub" / ".." / ".." / "repo") == root.resolve()


def test_is_within():
    assert is_within(Path("/a/b"), Path("/a")) and is_within(Path("/a"), Path("/a"))
    assert not is_within(Path("/a"), Path("/a/b")) and not is_within(Path("/ab"), Path("/a"))


def test_set_head_helper_moves_a_checkout(tmp_path):
    root = make_checkout(tmp_path / "repo")
    set_head(root / ".git", commit=OTHER_COMMIT)
    assert read_checked_out(root).commit == OTHER_COMMIT


# ================================================================ review fixes (ADR-0022, 15.10)
def test_no_link_is_followed_on_the_way_to_a_file_either(tmp_path):
    """L1. A link in the last place was refused before. One in a directory
    on the way (``refs``, ``heads``, a part of the branch's name) read a
    file outside the repository."""
    outside = tmp_path / "outside"
    (outside / "heads" / "feat").mkdir(parents=True)
    (outside / "heads" / "main").write_text(f"{OTHER_COMMIT}\n", encoding="utf-8")
    (outside / "heads" / "feat" / "x").write_text(f"{OTHER_COMMIT}\n", encoding="utf-8")

    root = make_checkout(tmp_path / "refs")
    (root / ".git" / "refs" / "heads" / "main").unlink()
    (root / ".git" / "refs" / "heads").rmdir()
    (root / ".git" / "refs").rmdir()
    _symlink(root / ".git" / "refs", outside)
    with pytest.raises(CheckoutError, match="no link"):
        read_checked_out(root)

    root = make_checkout(tmp_path / "heads")
    (root / ".git" / "refs" / "heads" / "main").unlink()
    (root / ".git" / "refs" / "heads").rmdir()
    _symlink(root / ".git" / "refs" / "heads", outside / "heads")
    with pytest.raises(CheckoutError, match="no link"):
        read_checked_out(root)

    root = make_checkout(tmp_path / "part", branch="feat/x")
    (root / ".git" / "refs" / "heads" / "feat" / "x").unlink()
    (root / ".git" / "refs" / "heads" / "feat").rmdir()
    _symlink(root / ".git" / "refs" / "heads" / "feat", outside / "heads" / "feat")
    with pytest.raises(CheckoutError, match="no link"):
        read_checked_out(root)


def test_a_git_file_or_commondir_that_leads_through_a_link_is_refused(tmp_path):
    """L1. The directory a pointer names is reached through directories
    alone."""
    main = make_checkout(tmp_path / "main")
    root = make_worktree(main, tmp_path / "wt")
    assert read_checked_out(root).commit == COMMIT
    private = main / ".git" / "worktrees" / "wt"
    _symlink(tmp_path / "alias", private)
    (root / ".git").write_text(f"gitdir: {tmp_path / 'alias'}\n", encoding="utf-8")
    with pytest.raises(CheckoutError, match="does not lead to a git directory"):
        read_checked_out(root)
    # Through a link in the middle of the path.
    _symlink(tmp_path / "main-alias", main)
    (root / ".git").write_text(
        f"gitdir: {tmp_path / 'main-alias' / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8"
    )
    with pytest.raises(CheckoutError, match="does not lead to a git directory"):
        read_checked_out(root)
    (root / ".git").write_text(f"gitdir: {private}\n", encoding="utf-8")
    assert read_checked_out(root).commit == COMMIT


def test_commondir_names_only_a_directory_the_git_directory_is_in(tmp_path):
    main = make_checkout(tmp_path / "main")
    root = make_worktree(main, tmp_path / "wt")
    private = main / ".git" / "worktrees" / "wt"
    elsewhere = make_checkout(tmp_path / "elsewhere", commit=OTHER_COMMIT, branch="work")
    for content in (str(elsewhere / ".git"), "../../../../elsewhere/.git", str(tmp_path / "no")):
        (private / "commondir").write_text(content + "\n", encoding="utf-8")
        with pytest.raises(CheckoutError, match="does not lead to a git directory"):
            read_checked_out(root)
    # In a checkout with its own .git the same file is refused in its own words.
    (main / ".git" / "commondir").write_text(str(elsewhere / ".git") + "\n", encoding="utf-8")
    with pytest.raises(CheckoutError, match="commondir of the checkout does not name"):
        read_checked_out(main)


def test_a_git_file_does_not_say_what_exists_on_the_machine(tmp_path):
    """L1. A ``.git`` file can name any directory. Whether that is one
    that exists, one that does not, a file, or a directory without a HEAD
    is the same sentence."""
    root = tmp_path / "wt"
    root.mkdir()
    there = tmp_path / "private-directory"
    there.mkdir()
    (there / "a-file").write_text("x", encoding="utf-8")
    with_bad_head = tmp_path / "bad-head"
    with_bad_head.mkdir()
    (with_bad_head / "HEAD").write_text(SECRET, encoding="utf-8")
    said = set()
    for target in (
        there,
        tmp_path / "missing",
        there / "a-file",
        with_bad_head,
        Path("relative/missing"),
    ):
        (root / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
        with pytest.raises(CheckoutError) as caught:
            read_checked_out(root)
        said.add(caught.value.message)
    for content in ("", "gitdir:", SECRET):
        (root / ".git").write_text(content, encoding="utf-8")
        with pytest.raises(CheckoutError) as caught:
            read_checked_out(root)
        said.add(caught.value.message)
    assert len(said) == 1 and SECRET not in said.pop()


def test_a_fifo_where_a_file_belongs_does_not_hold_the_command(tmp_path):
    """L1. Opened without waiting, and what was opened must be a regular
    file."""
    if not hasattr(os, "mkfifo"):
        pytest.skip("this platform has no FIFO")
    root = make_checkout(tmp_path / "repo")
    (root / ".git" / "HEAD").unlink()
    os.mkfifo(root / ".git" / "HEAD")
    with pytest.raises(CheckoutError, match="not a regular file"):
        read_checked_out(root)


def test_a_file_swapped_for_something_else_after_it_was_looked_at_is_not_read(
    tmp_path, monkeypatch
):
    """L1. Between the look and the open, the name can come to mean
    something else. The open itself follows no link, and the open file is
    looked at again."""
    from vanthor.forge import checkout as module

    outside = tmp_path / "outside"
    outside.write_text(f"{OTHER_COMMIT}\n", encoding="utf-8")
    root = make_checkout(tmp_path / "link", branch="")
    real_kind = module._kind

    def swapped_for_a_link(path):
        kind = real_kind(path)
        if path.name == "HEAD" and kind == "file":
            path.unlink()
            os.symlink(outside, path)
        return kind

    monkeypatch.setattr(module, "_kind", swapped_for_a_link)
    if getattr(os, "O_NOFOLLOW", 0):
        with pytest.raises(CheckoutError, match="can't be read"):
            read_checked_out(root)

    if hasattr(os, "mkfifo"):
        root = make_checkout(tmp_path / "fifo", branch="")

        def swapped_for_a_fifo(path):
            kind = real_kind(path)
            if path.name == "HEAD" and kind == "file":
                path.unlink()
                os.mkfifo(path)
            return kind

        monkeypatch.setattr(module, "_kind", swapped_for_a_fifo)
        with pytest.raises(CheckoutError, match="not a regular file"):
            read_checked_out(root)


def test_an_empty_directory_where_a_packed_branch_was_is_no_ref_file(tmp_path):
    """L2. git leaves ``refs/heads/a`` behind as a directory after ``a/b``
    was deleted, and a branch ``a`` can then live in packed-refs."""
    root = make_checkout(tmp_path / "repo", packed=True)
    (root / ".git" / "refs" / "heads" / "main").mkdir()
    assert read_checked_out(root) == CheckedOut(commit=COMMIT, branch="main")
    # With no packed ref either, the branch has no commit, as before.
    (root / ".git" / "packed-refs").unlink()
    with pytest.raises(CheckoutError, match="no commit yet"):
        read_checked_out(root)
    # A directory where HEAD or packed-refs belongs is still refused.
    (root / ".git" / "packed-refs").mkdir()
    with pytest.raises(CheckoutError, match="packed-refs"):
        read_checked_out(root)
