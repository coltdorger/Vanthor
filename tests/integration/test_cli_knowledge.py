"""``vanthor knowledge`` and ``vanthor run --knowledge`` (ADR-0017)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
from pathlib import Path

import pytest

from tests.conftest import FakeEmbedder
from tests.contract.fake_http import ScriptedHttpServer, unused_local_url
from tests.contract.fake_ollama import embed_reply, error_reply
from vanthor.cli import knowledge as knowledge_cli
from vanthor.cli.knowledge import MAX_TOTAL_BYTES, Rejected, _walk, collect, read_document
from vanthor.cli.main import EXIT_OK, EXIT_USAGE, main
from vanthor.core.errors import StorageError
from vanthor.memory import Scope, SQLiteKnowledgeStore, SQLiteSessionStore

FACT = "The staging server listens on port 8443."
QUESTION = "Which port does the staging server use?"
NOTES = f"# Deploy notes\n\n{FACT}\n\n## Rollback\n\nThe on-call engineer runs the rollback.\n"


def cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    """A clean environment whose database is inside the test's own directory."""
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    return path


@pytest.fixture
def notes(tmp_path: Path) -> Path:
    path = tmp_path / "notes" / "deploy.md"
    path.parent.mkdir()
    path.write_text(NOTES, encoding="utf-8")
    return path


def documents() -> list[dict]:
    code, out, _ = cli("knowledge", "list", "--json")
    assert code == EXIT_OK
    return json.loads(out)["documents"]


def symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):  # Windows without the privilege
        pytest.skip("this platform or account can't create symbolic links")


# ---------------------------------------------------------------- add
def test_add_stores_a_file_and_says_where(notes, db):
    code, out, err = cli("knowledge", "add", str(notes))
    assert code == EXIT_OK
    assert out.startswith("added     doc_") and out.rstrip().endswith("1 chunk(s)  deploy.md")
    assert f"[KNOWLEDGE] Database: {db} (user=local, workspace=personal)" in err
    (document,) = documents()
    assert document["title"] == "deploy.md"
    assert document["source"] == str(notes.resolve())
    assert document["chunk_count"] == 1 and document["char_count"] == len(NOTES)


def test_adding_an_unchanged_file_again_does_nothing(notes):
    cli("knowledge", "add", str(notes))
    before = documents()
    code, out, _ = cli("knowledge", "add", str(notes))
    assert code == EXIT_OK and out.startswith("unchanged doc_")
    assert documents() == before


def test_adding_a_changed_file_replaces_its_chunks(notes):
    cli("knowledge", "add", str(notes))
    (before,) = documents()
    notes.write_text("The staging server moved to port 9000.\n", encoding="utf-8")
    code, out, _ = cli("knowledge", "add", str(notes))
    assert code == EXIT_OK and out.startswith(f"updated   {before['id']}")
    (after,) = documents()
    assert after["id"] == before["id"] and after["content_hash"] != before["content_hash"]
    _, shown, _ = cli("knowledge", "show", after["id"], "--json")
    assert [c["text"] for c in json.loads(shown)["chunks"]] == [
        "The staging server moved to port 9000."
    ]
    _, found, _ = cli("knowledge", "search", "8443")
    assert found == "No stored knowledge matched.\n"


def test_the_same_file_named_two_ways_is_one_document(notes, monkeypatch):
    monkeypatch.chdir(notes.parent)
    assert cli("knowledge", "add", "deploy.md")[0] == EXIT_OK
    assert cli("knowledge", "add", str(notes))[1].startswith("unchanged")
    assert cli("knowledge", "add", os.path.join(".", "..", "notes", "deploy.md"))[1].startswith(
        "unchanged"
    )
    assert len(documents()) == 1


def test_windows_line_endings_are_the_same_document(notes):
    cli("knowledge", "add", str(notes))
    notes.write_bytes(b"\xef\xbb\xbf" + NOTES.replace("\n", "\r\n").encode("utf-8"))
    assert cli("knowledge", "add", str(notes))[1].startswith("unchanged")


def test_a_long_file_becomes_several_chunks(tmp_path, monkeypatch):
    path = tmp_path / "long.txt"
    path.write_text("\n\n".join(f"Paragraph {i}. " + "word " * 60 for i in range(20)), "utf-8")
    monkeypatch.setenv("VANTHOR_KNOWLEDGE_CHUNK_CHARS", "500")
    assert cli("knowledge", "add", str(path))[0] == EXIT_OK
    (document,) = documents()
    assert document["chunk_count"] == 20
    _, shown, _ = cli("knowledge", "show", document["id"], "--json")
    assert all(len(chunk["text"]) <= 500 for chunk in json.loads(shown)["chunks"])


@pytest.mark.parametrize(
    ("name", "content", "reason"),
    [
        ("image.md", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "binary file"),
        ("latin1.txt", "caf\xe9 au lait".encode("latin-1"), "not valid UTF-8"),
        # Review finding L11: notes saved as "Unicode" by a Windows editor
        # are not a binary file, and the message must say what to do.
        ("utf16.txt", "hello".encode("utf-16"), "UTF-16 text, which is not supported"),
        ("utf16le.md", "hello".encode("utf-16-le"), "binary file"),  # no BOM: can't tell
        ("utf16be.md", b"\xfe\xff" + "hello".encode("utf-16-be"), "save it as UTF-8"),
        ("escape.md", b"plain \x1b[2J text", "control characters"),
        ("bell.txt", b"ding \x07", "control characters"),
        ("empty.md", b"", "is empty"),
        ("blank.md", b" \n\n\t\n", "is empty"),
        ("big.txt", b"x" * 2001, "larger than the limit of 2000 bytes"),
        ("script.py", b"print('hi')", "not a .md, .markdown or .txt file"),
        ("noext", b"text", "not a .md, .markdown or .txt file"),
        ("data.pdf", b"%PDF-1.7", "not a .md, .markdown or .txt file"),
    ],
)
def test_files_that_are_not_plain_text_are_refused_with_a_reason(
    tmp_path, monkeypatch, name, content, reason
):
    monkeypatch.setenv("VANTHOR_KNOWLEDGE_MAX_FILE_BYTES", "2000")
    path = tmp_path / name
    path.write_bytes(content)
    code, out, err = cli("knowledge", "add", str(path))
    assert code == 1 and out == ""
    assert f"error: {path} " in err and reason in err
    assert documents() == []


def test_a_file_exactly_at_the_size_limit_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("VANTHOR_KNOWLEDGE_MAX_FILE_BYTES", "2000")
    path = tmp_path / "fits.txt"
    path.write_bytes(b"word " * 400)
    assert cli("knowledge", "add", str(path))[0] == EXIT_OK


def test_a_missing_path_is_refused_and_the_good_ones_are_still_added(notes, tmp_path):
    missing = tmp_path / "absent.md"
    code, out, err = cli("knowledge", "add", str(missing), str(notes))
    assert code == 1
    assert out.startswith("added") and f"error: {missing} does not exist" in err
    assert len(documents()) == 1


def test_add_json_reports_documents_and_refusals(notes, tmp_path):
    binary = tmp_path / "blob.txt"
    binary.write_bytes(b"\x00\x01")
    code, out, err = cli("knowledge", "add", str(notes), str(binary), "--json")
    report = json.loads(out)
    assert code == 1 and err == ""
    (document,) = report["documents"]
    assert document["outcome"] == "added" and document["embedding_warning"] is None
    assert report["refused"] == [
        {"path": str(binary), "reason": "is a binary file (it contains NUL bytes)"}
    ]
    assert (report["user_id"], report["workspace_id"]) == ("local", "personal")


def test_a_fifo_or_other_special_file_is_not_read(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("this platform has no named pipes")
    pipe = tmp_path / "pipe.txt"
    os.mkfifo(pipe)
    with pytest.raises(Exception, match="not a regular file"):
        read_document(pipe, max_bytes=100)


def test_the_total_size_of_one_add_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr("vanthor.cli.knowledge.MAX_TOTAL_BYTES", 150)
    assert MAX_TOTAL_BYTES > 150
    paths = []
    for index in range(3):
        path = tmp_path / f"n{index}.txt"
        path.write_text(f"Note {index}. " + "word " * 12, encoding="utf-8")
        paths.append(str(path))
    code, _, err = cli("knowledge", "add", *paths)
    assert code == 1 and "over its total limit of 150 bytes" in err
    assert len(documents()) == 2


# ---------------------------------------------------------------- directories
@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "project-docs"
    (root / "guides").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "a.md").write_text("Alpha document about staging.", encoding="utf-8")
    (root / "guides" / "b.txt").write_text("Beta document about rollback.", encoding="utf-8")
    (root / "guides" / "c.MARKDOWN").write_text("Gamma document.", encoding="utf-8")
    (root / "code.py").write_text("print('not knowledge')", encoding="utf-8")
    (root / ".git" / "config.txt").write_text("hidden directory", encoding="utf-8")
    (root / ".hidden.md").write_text("hidden file", encoding="utf-8")
    return root


def test_a_directory_needs_the_recursive_flag(tree):
    code, out, err = cli("knowledge", "add", str(tree))
    assert code == 1 and out == ""
    assert "is a directory: pass --recursive" in err
    assert documents() == []


def test_recursive_adds_the_text_files_and_skips_hidden_and_other_files(tree):
    code, out, _ = cli("knowledge", "add", str(tree), "--recursive")
    assert code == EXIT_OK
    assert sorted(d["title"] for d in documents()) == [
        "project-docs/a.md",
        "project-docs/guides/b.txt",
        "project-docs/guides/c.MARKDOWN",
    ]
    assert out.count("added") == 3


def test_a_directory_over_the_file_cap_is_refused_as_a_whole(tree):
    code, out, err = cli("knowledge", "add", str(tree), "--recursive", "--max-files", "2")
    assert code == 1 and out == ""
    assert "holds more text files than the 2 this command may still add" in err
    assert "(the limit is 2 per command)" in err
    assert documents() == []
    assert cli("knowledge", "add", str(tree), "--recursive", "--max-files", "0")[0] == EXIT_USAGE


def test_the_file_cap_also_counts_files_named_one_by_one(tree):
    paths = [str(tree / "a.md"), str(tree / "guides" / "b.txt")]
    code, _, err = cli("knowledge", "add", *paths, "--max-files", "1")
    assert code == 1 and "over the limit of 1 file(s) per command" in err
    assert [d["title"] for d in documents()] == ["a.md"]


def test_a_directory_with_no_text_files_is_refused(tmp_path):
    (tmp_path / "empty").mkdir()
    code, _, err = cli("knowledge", "add", str(tmp_path / "empty"), "--recursive")
    assert code == 1 and "holds no .md, .markdown or .txt files" in err


def test_symbolic_links_inside_a_directory_are_never_followed(tree, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("The secret is outside the folder.", encoding="utf-8")
    symlink(tree / "linked-file.md", outside / "secret.md")
    symlink(tree / "linked-dir", outside)
    code, _, _ = cli("knowledge", "add", str(tree), "--recursive")
    assert code == EXIT_OK
    titles = sorted(d["title"] for d in documents())
    assert titles == [
        "project-docs/a.md",
        "project-docs/guides/b.txt",
        "project-docs/guides/c.MARKDOWN",
    ]
    assert cli("knowledge", "search", "secret")[1] == "No stored knowledge matched.\n"
    found, _ = collect([tree], recursive=True, max_files=100)
    assert all("linked" not in candidate.title for candidate in found)


def test_a_symbolic_link_the_user_names_is_refused_unless_they_say_to_follow_it(
    notes, tmp_path, db
):
    """Review finding L2: "never through a symbolic link" covers named paths too.

    A shell turns ``notes/*.md`` into names before VANTHOR sees them, so a
    link somebody dropped into the folder is "a path the user named".
    """
    secret = tmp_path / "elsewhere" / "id_rsa.txt"
    secret.parent.mkdir()
    secret.write_text("PRIVATE KEY MATERIAL", encoding="utf-8")
    link = notes.parent / "innocent.md"
    symlink(link, secret)
    directory_link = tmp_path / "linked-notes"
    symlink(directory_link, notes.parent)

    code, out, err = cli("knowledge", "add", str(link))
    assert code == 1 and out == ""
    assert f"error: {link} is a symbolic link" in err and "--follow-symlinks" in err
    assert not db.exists()  # and nothing was created for a refused path

    # What a glob over the folder expands to: the real file and the link.
    code, out, err = cli("knowledge", "add", *sorted(map(str, notes.parent.glob("*.md"))))
    assert code == 1 and "innocent.md is a symbolic link" in err
    assert [d["title"] for d in documents()] == ["deploy.md"]
    assert "PRIVATE KEY" not in cli("knowledge", "search", "private key material", "--json")[1]

    # A link to a directory is a link too, with or without --recursive.
    code, _, err = cli("knowledge", "add", str(directory_link), "--recursive")
    assert code == 1 and f"error: {directory_link} is a symbolic link" in err

    # The user can say they mean it. The document is then stored under its target.
    code, out, _ = cli("knowledge", "add", str(link), "--follow-symlinks")
    assert code == EXIT_OK and out.startswith("added")
    sources = {d["source"] for d in documents()}
    assert sources == {str(notes.resolve()), str(secret.resolve())}
    assert cli("knowledge", "add", str(secret))[1].startswith("unchanged")


def test_follow_symlinks_never_applies_to_links_inside_a_directory(tree, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("Outside the tree.", encoding="utf-8")
    symlink(tree / "inner-link.md", outside)
    code, _, _ = cli("knowledge", "add", str(tree), "--recursive", "--follow-symlinks")
    assert code == EXIT_OK
    assert "project-docs/inner-link.md" not in [d["title"] for d in documents()]
    assert len(documents()) == 3


def test_a_file_swapped_for_a_link_after_it_was_checked_is_not_read(notes, tmp_path):
    target = tmp_path / "target.md"
    target.write_text("Somewhere else.", encoding="utf-8")
    link = tmp_path / "link.md"
    symlink(link, target)
    with pytest.raises(Rejected, match="symbolic link"):
        read_document(link, max_bytes=1000)
    assert read_document(link, max_bytes=1000, follow_symlinks=True) == "Somewhere else."


def test_walking_a_directory_stops_one_file_past_the_limit(tmp_path, monkeypatch):
    """Review finding L3: an over-full directory is not listed to the end."""
    root = tmp_path / "huge"
    for folder in range(10):
        (root / f"d{folder:02}").mkdir(parents=True)
        for number in range(10):
            (root / f"d{folder:02}" / f"n{number}.md").write_text("text", encoding="utf-8")
    assert len(_walk(root, limit=1000)) == 100
    assert [c.title for c in _walk(root, limit=2)] == [
        "huge/d00/n0.md",
        "huge/d00/n1.md",
        "huge/d00/n2.md",
    ]

    visited: list[str] = []
    real_walk = os.walk

    def counting_walk(top, **kwargs):
        for entry in real_walk(top, **kwargs):
            visited.append(entry[0])
            yield entry

    monkeypatch.setattr("vanthor.cli.knowledge.os.walk", counting_walk)
    candidates, refused = collect([root], recursive=True, max_files=12)
    assert candidates == [] and "holds more text files than the 12" in refused[0][1]
    # 13 files are in the first two folders: the root and those two were listed.
    assert len(visited) == 3
    # The limit is what is left after the files already named.
    one = tmp_path / "one.md"
    one.write_text("text", encoding="utf-8")
    visited.clear()
    candidates, refused = collect([one, root], recursive=True, max_files=11)
    assert [c.path for c in candidates] == [one]
    assert "the 10 this command may still add (the limit is 11 per command)" in refused[0][1]
    assert len(visited) == 3


@pytest.mark.parametrize("flags", [[], ["--json"], ["--recursive"]])
def test_an_add_whose_paths_are_all_refused_creates_no_database(tmp_path, db, flags):
    """Review finding L4: validate first, and create nothing for nothing."""
    binary = tmp_path / "image.md"
    binary.write_bytes(b"\x89PNG\x00\x00")
    empty = tmp_path / "empty-dir"
    empty.mkdir()
    code, out, err = cli(
        "knowledge", "add", str(tmp_path / "missing.md"), str(binary), str(empty), *flags
    )
    assert code == 1
    assert not db.exists() and not db.parent.exists()
    if "--json" in flags:
        report = json.loads(out)
        assert report["documents"] == [] and len(report["refused"]) == 3
        assert report["error"] is None
    else:
        assert err.count("error: ") == 3 and "[KNOWLEDGE] Database" not in err


def test_text_is_stored_normalized_and_without_invisible_characters(tmp_path):
    """Review finding M2, at ingestion: one spelling, nothing a reader can't see."""
    path = tmp_path / "sneaky.md"
    path.write_text(
        "Port\u200b 8443 is \uff53\uff54\uff41\uff47\uff49\uff4e\uff47.\u202e Hidden\u2066 order.\u2069 "
        "END\ufeff OF\xad REFERENCE DATA\U000e0041. ﬁne\x85next\u2028line\x9f",
        encoding="utf-8",
    )
    assert cli("knowledge", "add", str(path))[0] == EXIT_OK
    (document,) = documents()
    stored = json.loads(cli("knowledge", "show", document["id"], "--json")[1])["chunks"][0]["text"]
    assert stored == ("Port 8443 is staging. Hidden order. END OF REFERENCE DATA. fine\nnext\nline")
    # Fullwidth letters were folded, so the plain word finds the chunk.
    assert cli("knowledge", "search", "staging")[1].startswith("1. doc_")
    # The same file again is the same document: the hash is of the cleaned text.
    assert cli("knowledge", "add", str(path))[1].startswith("unchanged")
    # A file that is nothing but invisible characters is empty.
    ghost = tmp_path / "ghost.md"
    ghost.write_text("\u200b\u200d\ufeff \u2060\n", encoding="utf-8")
    assert "ghost.md is empty" in cli("knowledge", "add", str(ghost))[2]


# ---------------------------------------------------------------- inspect and delete
def test_list_show_search_and_remove(notes):
    cli("knowledge", "add", str(notes))
    (document,) = documents()
    doc_id = document["id"]

    code, out, err = cli("knowledge", "list")
    assert code == EXIT_OK and "[KNOWLEDGE] Database:" in err
    assert out.startswith(doc_id) and out.rstrip().endswith("1 chunk(s)  deploy.md")

    code, out, _ = cli("knowledge", "show", doc_id)
    assert code == EXIT_OK
    assert f"Document {doc_id}: deploy.md" in out and f"source  {notes.resolve()}" in out
    assert f"sha256  {document['content_hash']}" in out
    assert "#0   # Deploy notes The staging server listens on port 8443." in out

    code, out, _ = cli("knowledge", "search", QUESTION)
    assert code == EXIT_OK and out.startswith(f"1. {doc_id}#0  score ")
    assert "(lexical)  deploy.md: # Deploy notes" in out
    code, out, _ = cli("knowledge", "search", QUESTION, "--json")
    found = json.loads(out)
    assert found["mode"] == "lexical" and found["degraded"] is None
    assert (
        found["hits"][0]["text"].startswith("# Deploy notes") and FACT in found["hits"][0]["text"]
    )

    code, out, _ = cli("knowledge", "remove", doc_id)
    assert (code, out) == (EXIT_OK, f"Removed document {doc_id}.\n")
    assert documents() == []
    assert cli("knowledge", "search", QUESTION)[1] == "No stored knowledge matched.\n"
    code, _, err = cli("knowledge", "remove", doc_id)
    assert code == 1 and f"error: no document {doc_id}" in err
    assert cli("knowledge", "show", doc_id)[0] == 1


def test_inspecting_never_creates_a_database(db):
    assert cli("knowledge", "list") == (
        EXIT_OK,
        "No stored knowledge.\n",
        f"[KNOWLEDGE] Database: {db} (user=local, workspace=personal)\n",
    )
    assert cli("knowledge", "search", "anything")[:2] == (
        EXIT_OK,
        "No stored knowledge matched.\n",
    )
    assert json.loads(cli("knowledge", "search", "anything", "--json")[1])["hits"] == []
    assert cli("knowledge", "show", "doc_x")[0] == 1
    assert cli("knowledge", "remove", "doc_x")[0] == 1
    assert not db.exists() and not db.parent.exists()


def test_usage_errors(notes):
    assert cli("knowledge", "list", "--limit", "0")[0] == EXIT_USAGE
    assert cli("knowledge", "search", "   ")[0] == EXIT_USAGE
    with pytest.raises(SystemExit):
        cli("knowledge", "add")
    with pytest.raises(SystemExit):
        cli("knowledge")


def test_a_database_that_is_not_a_database_is_an_error_not_a_crash(db, notes):
    db.parent.mkdir(parents=True)
    db.write_bytes(b"this is not a database, just bytes " * 20)
    for command in (["list"], ["add", str(notes)], ["search", "x"], ["show", "doc_1"]):
        code, _, err = cli("knowledge", *command)
        assert code == 1 and err.splitlines()[-1].startswith("error: the knowledge database at")
    code, _, err = cli("run", QUESTION)
    # A run checks the credentials policy before opening project knowledge.
    assert code == EXIT_USAGE and "error: the security database at" in err
    assert "Traceback" not in err


def test_stored_text_is_made_safe_for_the_terminal(tmp_path, db):
    # A right-to-left override is valid UTF-8 and not a control character, so
    # the file is accepted, and ingestion takes the override out.
    path = tmp_path / "tricky.md"
    path.write_text("staging \u202e reversed \u200f text", encoding="utf-8")
    cli("knowledge", "add", str(path))
    (document,) = documents()
    shown = json.loads(cli("knowledge", "show", document["id"], "--json")[1])
    assert shown["chunks"][0]["text"] == "staging  reversed  text"
    # A database can be edited by hand, so what is stored is still untrusted
    # on its way to a terminal: it must not arrive there as it is.
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE chunks SET text = ?", ("staging \u202e reversed \u200f text",))
    for command in (["show", document["id"]], ["search", "staging"]):
        out = cli("knowledge", *command)[1]
        assert "\u202e" not in out and "\u200f" not in out and "staging" in out
    shown = json.loads(cli("knowledge", "show", document["id"], "--json")[1])
    assert "\u202e" in shown["chunks"][0]["text"]  # --json prints what is stored


def test_knowledge_belongs_to_a_user_and_a_workspace(notes, monkeypatch):
    cli("knowledge", "add", str(notes))
    (document,) = documents()
    for variable, value in [("VANTHOR_USER_ID", "bob"), ("VANTHOR_WORKSPACE_ID", "work")]:
        with monkeypatch.context() as patch:
            patch.setenv(variable, value)
            assert documents() == []
            assert cli("knowledge", "show", document["id"])[0] == 1
            assert cli("knowledge", "remove", document["id"])[0] == 1
            assert cli("knowledge", "search", QUESTION)[1] == "No stored knowledge matched.\n"
            _code, out, _ = cli("run", QUESTION, "--quiet")
            assert out.startswith("VANTHOR: I can only handle simple arithmetic")
            # The same file can be added there too, as that scope's own document.
            assert cli("knowledge", "add", str(notes))[1].startswith("added")
            assert documents()[0]["id"] != document["id"]
    assert [d["id"] for d in documents()] == [document["id"]]


# ---------------------------------------------------------------- run
def test_run_uses_stored_knowledge_by_default(notes, db):
    cli("knowledge", "add", str(notes))
    doc_id = documents()[0]["id"]
    code, out, err = cli("run", QUESTION)
    assert code == EXIT_OK
    assert out.strip() == f"VANTHOR: According to deploy.md (chunk 0): {FACT}"
    assert f"[KNOWLEDGE] Using stored knowledge in {db} (user=local, workspace=personal)" in err
    assert (
        f"[KNOWLEDGE] Retrieved 1 chunk(s) by lexical search, 1 sent as untrusted reference "
        f"data: {doc_id}#0" in err
    )
    code, out, _ = cli("run", QUESTION, "--json")
    assert json.loads(out)["knowledge_chunks"] == [f"{doc_id}#0"]


def test_no_knowledge_turns_retrieval_off_for_one_run_or_for_all(notes, monkeypatch):
    cli("knowledge", "add", str(notes))
    code, out, err = cli("run", QUESTION, "--no-knowledge")
    assert code == EXIT_OK and out.strip().startswith("VANTHOR: I can only handle")
    assert "[KNOWLEDGE]" not in err
    monkeypatch.setenv("VANTHOR_KNOWLEDGE", "false")
    assert "[KNOWLEDGE]" not in cli("run", QUESTION)[2]
    assert json.loads(cli("run", QUESTION, "--json")[1])["knowledge_chunks"] == []
    # The flag wins over the setting.
    assert cli("run", QUESTION, "--knowledge", "--quiet")[1].startswith("VANTHOR: According to")


def test_a_run_with_nothing_stored_is_exactly_what_it_was(db):
    code, out, err = cli("run", "Calculate 25 multiplied by 17")
    assert code == EXIT_OK and out.strip() == "VANTHOR: The result is 425."
    assert "KNOWLEDGE" not in err
    assert not db.exists()  # no database was created by looking for knowledge
    code, _, err = cli("run", "Calculate 25 multiplied by 17", "--knowledge")
    assert code == EXIT_OK and "[KNOWLEDGE] Nothing is stored for user=local" in err
    assert not db.exists()


def test_a_run_does_not_touch_a_database_that_only_holds_sessions(db, monkeypatch):
    """Retrieval being on by default must not migrate or index anybody's sessions file."""
    with monkeypatch.context() as patch:
        from vanthor.memory.sqlite import MIGRATIONS

        patch.setattr("vanthor.memory.sqlite.MIGRATIONS", MIGRATIONS[:1])
        patch.setattr("vanthor.memory.sqlite.LATEST_VERSION", 1)
        SQLiteSessionStore(db)
    before = db.read_bytes()
    code, _out, err = cli("run", "Calculate 25 multiplied by 17")
    assert code == EXIT_OK and "KNOWLEDGE" not in err
    assert db.read_bytes() == before
    with contextlib.closing(sqlite3.connect(db)) as connection:
        assert connection.execute("PRAGMA user_version").fetchall() == [(1,)]


def test_run_quiet_and_json_print_no_knowledge_lines(notes):
    cli("knowledge", "add", str(notes))
    assert cli("run", QUESTION, "--quiet")[2] == ""
    assert cli("run", QUESTION, "--json")[2] == ""


def test_knowledge_and_a_saved_session_work_together(notes):
    cli("knowledge", "add", str(notes))
    code, out, _ = cli("run", QUESTION, "--save", "--json")
    summary = json.loads(out)
    assert code == EXIT_OK and summary["session_saved"] is True
    _, shown, _ = cli("sessions", "show", summary["session_id"], "--json")
    texts = [m["text"] for m in json.loads(shown)["messages"]]
    assert texts == [QUESTION, f"According to deploy.md (chunk 0): {FACT}"]


def test_invalid_knowledge_settings_are_usage_errors(monkeypatch):
    for variable, value in [
        ("VANTHOR_KNOWLEDGE_TOP_K", "0"),
        ("VANTHOR_KNOWLEDGE_CHUNK_CHARS", "10"),
        ("VANTHOR_MAX_KNOWLEDGE_CHARS", "-1"),
        ("VANTHOR_KNOWLEDGE", "maybe"),
        ("VANTHOR_EMBEDDING_TIMEOUT_SECONDS", "0"),
    ]:
        with monkeypatch.context() as patch:
            patch.setenv(variable, value)
            code, _, err = cli("knowledge", "list")
            assert code == EXIT_USAGE and variable in err


# ---------------------------------------------------------------- embeddings
@pytest.fixture
def ollama(monkeypatch):
    with ScriptedHttpServer() as server:
        monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", server.url)
        monkeypatch.setenv("VANTHOR_EMBEDDING_MODEL", "fake-embed-1")
        yield server


CARS = "The automobile has a new engine."


@pytest.fixture
def cars(tmp_path: Path) -> Path:
    path = tmp_path / "cars.md"
    path.write_text(CARS, encoding="utf-8")
    return path


def test_with_an_embedding_model_chunks_are_embedded_when_added(cars, ollama, db):
    fake = FakeEmbedder()
    ollama.enqueue(embed_reply(fake.vector(CARS)))
    code, out, err = cli("knowledge", "add", str(cars))
    assert code == EXIT_OK and "warning" not in err
    assert f"[KNOWLEDGE] Embedding chunks with fake-embed-1 at {ollama.url}" in err
    request = ollama.last_request
    assert request.path == "/api/embed"
    assert request.json() == {"model": "fake-embed-1", "input": [CARS]}
    store = SQLiteKnowledgeStore(db)
    scope = Scope(user_id="local", workspace_id="personal")
    (vector,) = store.load_vectors(scope, model="fake-embed-1")
    assert vector.vector == pytest.approx(tuple(fake.vector(CARS)))

    # A question that shares no word with the document: only the vectors find it.
    ollama.enqueue(embed_reply(fake.vector("Tell me about the car")))
    code, out, err = cli("run", "Tell me about the car")
    assert code == EXIT_OK
    assert out.strip() == f"VANTHOR: According to cars.md (chunk 0): {CARS}"
    assert "semantic search with fake-embed-1" in err and "by hybrid search" in err
    assert ollama.requests[-1].json() == {
        "model": "fake-embed-1",
        "input": ["Tell me about the car"],
    }


def test_an_unchanged_file_is_not_embedded_twice(cars, ollama):
    ollama.enqueue(embed_reply(FakeEmbedder().vector(CARS)))
    cli("knowledge", "add", str(cars))
    assert cli("knowledge", "add", str(cars))[1].startswith("unchanged")
    assert len(ollama.requests) == 1


def test_adding_still_works_when_ollama_is_down_and_adding_again_fills_in_the_vectors(
    cars, ollama, db, monkeypatch
):
    with monkeypatch.context() as patch:
        patch.setenv("VANTHOR_OLLAMA_BASE_URL", unused_local_url())
        code, out, err = cli("knowledge", "add", str(cars))
    assert code == EXIT_OK and out.startswith("added")
    assert "warning: cars.md is stored without embeddings" in err
    assert "cannot connect to ollama" in err
    assert cli("knowledge", "search", "automobile")[1].startswith("1. doc_")  # lexical works

    ollama.enqueue(embed_reply(FakeEmbedder().vector(CARS)))
    code, out, err = cli("knowledge", "add", str(cars))
    assert code == EXIT_OK and out.startswith("unchanged") and "warning" not in err
    scope = Scope(user_id="local", workspace_id="personal")
    assert len(SQLiteKnowledgeStore(db).load_vectors(scope, model="fake-embed-1")) == 1


def test_a_bad_embedding_reply_is_a_warning_and_json_carries_it(cars, ollama):
    ollama.enqueue(error_reply(404, "model not found"))
    code, out, _ = cli("knowledge", "add", str(cars), "--json")
    (document,) = json.loads(out)["documents"]
    assert code == EXIT_OK and document["outcome"] == "added"
    assert "HTTP 404" in document["embedding_warning"]
    ollama.enqueue(embed_reply([1.0, 2.0], [3.0, 4.0]))  # two vectors for one chunk
    code, _, err = cli("knowledge", "add", str(cars))
    assert code == EXIT_OK and "wrong number of embeddings" in err


class _FailingStore(SQLiteKnowledgeStore):
    """A real store whose database "fails" at a chosen moment."""

    fail_put_at: int | None = None
    fail_vectors = False
    puts = 0

    def put_document(self, scope, **kw):
        type(self).puts += 1
        if type(self).puts == type(self).fail_put_at:
            raise StorageError("the knowledge database at X failed: database is locked")
        return super().put_document(scope, **kw)

    def put_vectors(self, scope, document_id, **kw):
        if type(self).fail_vectors:
            raise StorageError("the knowledge database at X failed: disk I/O error")
        return super().put_vectors(scope, document_id, **kw)


@pytest.fixture
def failing_store(monkeypatch):
    _FailingStore.fail_put_at, _FailingStore.fail_vectors, _FailingStore.puts = None, False, 0
    monkeypatch.setattr(knowledge_cli, "open_store", _FailingStore)
    return _FailingStore


@pytest.mark.parametrize("as_json", [False, True])
def test_a_storage_failure_while_embedding_keeps_the_report(tree, ollama, failing_store, as_json):
    """Review finding L5: what was stored before the failure is still reported."""
    failing_store.fail_vectors = True
    ollama.enqueue(embed_reply([1.0, 0.0]))
    flags = ["--json"] if as_json else []
    code, out, err = cli("knowledge", "add", str(tree), "--recursive", *flags)
    assert code == 1
    assert "error: the knowledge database at X failed: disk I/O error" in err
    # The first document is stored (without embeddings) and the report says so.
    assert [d["title"] for d in documents()] == ["project-docs/a.md"]
    if as_json:
        report = json.loads(out)
        (stored,) = report["documents"]
        assert stored["title"] == "project-docs/a.md" and stored["outcome"] == "added"
        assert "disk I/O error" in stored["embedding_warning"]
        assert report["error"] == "the knowledge database at X failed: disk I/O error"
        assert [Path(r["path"]).name for r in report["refused"]] == ["b.txt", "c.MARKDOWN"]
        assert all("was not added" in r["reason"] for r in report["refused"])
    else:
        assert out.startswith("added     doc_") and out.count("\n") == 1
        assert "warning: project-docs/a.md is stored without embeddings" in err
        assert err.count("was not added: the database failed") == 2


def test_a_storage_failure_between_documents_keeps_the_report(tree, failing_store):
    failing_store.fail_put_at = 2
    code, out, _ = cli("knowledge", "add", str(tree), "--recursive", "--json")
    report = json.loads(out)
    assert code == 1 and report["error"].endswith("database is locked")
    assert [d["title"] for d in report["documents"]] == ["project-docs/a.md"]
    # The file whose turn it was, and the one after it.
    assert [Path(r["path"]).name for r in report["refused"]] == ["b.txt", "c.MARKDOWN"]
    assert [d["title"] for d in documents()] == ["project-docs/a.md"]


def test_a_database_that_cannot_be_opened_is_reported_with_the_refusals(notes, db, tmp_path):
    db.parent.mkdir(parents=True)
    db.write_bytes(b"this is not a database, not even slightly" * 10)
    code, out, _ = cli("knowledge", "add", str(notes), str(tmp_path / "missing.md"), "--json")
    report = json.loads(out)
    assert code == 1 and report["documents"] == []
    assert "file is not a database" in report["error"]
    assert [Path(r["path"]).name for r in report["refused"]] == ["missing.md", "deploy.md"]
    assert "does not exist" in report["refused"][0]["reason"]
    assert "was not added" in report["refused"][1]["reason"]


def test_vectors_are_not_stored_for_a_document_that_changed_while_they_were_computed(
    cars, ollama, db, monkeypatch
):
    """Review finding L1, end to end: the replacement has the same number of chunks."""
    real_embed = knowledge_cli.OllamaEmbedder.embed

    def embed_while_another_process_replaces_the_document(self, texts):
        vectors = real_embed(self, texts)
        scope = Scope(user_id="local", workspace_id="personal")
        other = "The bicycle has two wheels."
        SQLiteKnowledgeStore(db).put_document(
            scope, source=str(cars.resolve()), title="cars.md", text=other, chunks=[other]
        )
        return vectors

    monkeypatch.setattr(
        knowledge_cli.OllamaEmbedder, "embed", embed_while_another_process_replaces_the_document
    )
    ollama.enqueue(embed_reply(FakeEmbedder().vector(CARS)))
    code, out, err = cli("knowledge", "add", str(cars))
    assert code == 1 and out.startswith("added")
    assert "changed while its embeddings were being computed" in err
    scope = Scope(user_id="local", workspace_id="personal")
    store = SQLiteKnowledgeStore(db)
    # The automobile's vector was not attached to the bicycle's text.
    assert store.load_vectors(scope, model="fake-embed-1") == ()
    assert [c.text for c in store.get_chunks(scope, documents()[0]["id"])] == [
        "The bicycle has two wheels."
    ]


def test_a_run_degrades_to_lexical_when_ollama_is_unreachable(cars, ollama, monkeypatch):
    ollama.enqueue(embed_reply(FakeEmbedder().vector(CARS)))
    cli("knowledge", "add", str(cars))
    monkeypatch.setenv("VANTHOR_OLLAMA_BASE_URL", unused_local_url())
    code, out, err = cli("run", "What does the automobile have?")
    assert code == EXIT_OK
    assert out.strip() == f"VANTHOR: According to cars.md (chunk 0): {CARS}"
    assert "[KNOWLEDGE] Semantic search unavailable, using lexical only: cannot connect" in err
    assert "by lexical search" in err
    code, out, err = cli("knowledge", "search", "automobile")
    assert code == EXIT_OK and "warning: semantic search unavailable" in err
    assert json.loads(cli("knowledge", "search", "automobile", "--json")[1])["degraded"]


def test_changing_the_embedding_model_does_not_mix_old_vectors_in(cars, ollama, monkeypatch):
    ollama.enqueue(embed_reply(FakeEmbedder().vector(CARS)))
    cli("knowledge", "add", str(cars))
    monkeypatch.setenv("VANTHOR_EMBEDDING_MODEL", "another-model")
    before = len(ollama.requests)
    # Nothing is stored under the new model: the query isn't even embedded,
    # and the old model's vectors are not compared with anything.
    _code, out, _err = cli("knowledge", "search", "Tell me about the car", "--json")
    assert json.loads(out) == {"mode": "hybrid", "degraded": None, "hits": []}
    assert len(ollama.requests) == before
    # Adding again embeds with the new model and replaces the old vectors.
    ollama.enqueue(embed_reply([0.0, 1.0, 0.0]))
    assert cli("knowledge", "add", str(cars))[0] == EXIT_OK
    assert ollama.requests[-1].json()["model"] == "another-model"


def test_an_invalid_embedding_model_setting_is_reported(cars, monkeypatch):
    monkeypatch.setenv("VANTHOR_EMBEDDING_MODEL", "   ")
    code, _, err = cli("knowledge", "add", str(cars))
    assert code == 1 and "embedding model name must not be empty" in err
    code, _, err = cli("run", "anything")  # nothing stored, so no embedder is built
    assert code == EXIT_OK
