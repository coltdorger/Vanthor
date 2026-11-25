"""Deterministic chunking (ADR-0017 section 3)."""

from __future__ import annotations

import pytest

from vanthor.memory.knowledge import (
    DEFAULT_CHUNK_CHARS,
    MAX_CHUNK_CHARS,
    MIN_CHUNK_CHARS,
    chunk_text,
    content_hash,
    normalize_text,
)


def squeeze(text: str) -> str:
    return "".join(text.split())


def paragraphs(count: int, size: int = 300) -> str:
    return "\n\n".join(
        f"Paragraph {index}. " + ("word " * (size // 5)).strip() for index in range(count)
    )


def test_a_short_text_is_one_chunk():
    assert chunk_text("One paragraph.\n\nAnother one.") == ("One paragraph.\n\nAnother one.",)


def test_empty_and_blank_text_has_no_chunks():
    assert chunk_text("") == ()
    assert chunk_text(" \n\n\t\n ") == ()


def test_chunking_is_deterministic():
    text = paragraphs(30)
    assert chunk_text(text) == chunk_text(text)
    assert len(chunk_text(text)) > 1


@pytest.mark.parametrize("limit", [MIN_CHUNK_CHARS, 500, DEFAULT_CHUNK_CHARS, MAX_CHUNK_CHARS])
def test_no_chunk_is_over_the_limit_and_nothing_is_lost(limit):
    text = (
        "# Title\n\n"
        + paragraphs(12)
        + "\n\n## Section\n\n"
        + ("long " * 900)
        + "\n\n"
        + ("x" * 3000)
        + "\n\nThe end."
    )
    chunks = chunk_text(text, max_chars=limit)
    assert all(0 < len(chunk) <= limit for chunk in chunks)
    assert all(chunk == chunk.strip() for chunk in chunks)
    # Every non-blank character, exactly once, in the original order.
    assert squeeze("".join(chunks)) == squeeze(text)


def test_blocks_are_packed_up_to_the_limit_and_cut_at_blank_lines():
    text = paragraphs(6, size=300)
    chunks = chunk_text(text, max_chars=700)
    # Two paragraphs of about 310 characters fit in 700, a third doesn't.
    assert len(chunks) == 3
    assert all(chunk.count("\n\n") == 1 for chunk in chunks)
    assert chunks[0].startswith("Paragraph 0.") and chunks[1].startswith("Paragraph 2.")


def test_a_heading_starts_a_new_chunk_once_the_current_one_has_some_text():
    body = "Sentence. " * 40  # about 400 characters
    text = f"# One\n\n{body}\n\n# Two\n\n{body}"
    chunks = chunk_text(text, max_chars=1200)
    assert len(chunks) == 2
    assert chunks[0].startswith("# One") and chunks[1].startswith("# Two")


def test_a_heading_right_after_a_heading_stays_in_the_same_chunk():
    # The chunk is nearly empty, so breaking would leave a heading alone.
    assert chunk_text("# Title\n\n## Subtitle\n\nText.") == ("# Title\n\n## Subtitle\n\nText.",)


def test_a_long_paragraph_is_cut_between_words():
    text = " ".join(f"word{index}" for index in range(400))
    chunks = chunk_text(text, max_chars=MIN_CHUNK_CHARS)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= MIN_CHUNK_CHARS
        assert all(piece.startswith("word") and piece[4:].isdigit() for piece in chunk.split())


def test_one_unbroken_run_longer_than_a_chunk_is_cut_hard():
    chunks = chunk_text("a" * 450 + " tail", max_chars=MIN_CHUNK_CHARS)
    assert [len(chunk) for chunk in chunks] == [200, 200, 55]
    assert chunks[-1] == "a" * 50 + " tail"


def test_windows_line_endings_and_a_byte_order_mark_give_the_same_chunks():
    unix = "# Title\n\nFirst paragraph.\n\nSecond paragraph."
    windows = "﻿" + unix.replace("\n", "\r\n")
    assert normalize_text(windows) == unix
    assert chunk_text(windows) == chunk_text(unix)
    assert content_hash(normalize_text(windows)) == content_hash(unix)


def test_blank_lines_with_spaces_in_them_still_separate_blocks():
    assert chunk_text("one\n \t\n\n  \ntwo", max_chars=MIN_CHUNK_CHARS) == ("one\n\ntwo",)


@pytest.mark.parametrize("limit", [0, MIN_CHUNK_CHARS - 1, MAX_CHUNK_CHARS + 1])
def test_a_chunk_size_outside_the_allowed_range_is_refused(limit):
    with pytest.raises(ValueError, match="max_chars"):
        chunk_text("text", max_chars=limit)


def test_the_content_hash_is_sha256_of_the_utf8_text():
    assert content_hash("") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    assert content_hash("héllo") != content_hash("hello")
