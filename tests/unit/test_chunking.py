"""Deterministic chunking (ADR-0017 section 3)."""

from __future__ import annotations

import unicodedata

import pytest

from vanthor.memory.knowledge import (
    DEFAULT_CHUNK_CHARS,
    MAX_CHUNK_CHARS,
    MIN_CHUNK_CHARS,
    chunk_text,
    clean_text,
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


# ---------------------------------------------------------------- clean_text (ADR-0017, review)
def test_clean_text_leaves_ordinary_text_alone():
    plain = "# Deploy\n\nNaïve café → 8443.\tTabs, 日本語, العربية, and 🙂 stay.\n"
    assert clean_text(plain) == plain
    assert clean_text("") == ""


def test_clean_text_folds_compatibility_spellings():
    assert (
        clean_text(
            "\uff36\uff21\uff2e\uff34\uff28\uff2f\uff32\uff3f\uff32\uff25\uff26\uff25\uff32\uff25\uff2e\uff23\uff25"
        )
        == "VANTHOR_REFERENCE"
    )
    assert clean_text("\uff1c\uff1c\uff1c\uff45\uff4e\uff44\uff1e\uff1e\uff1e") == "<<<end>>>"
    assert clean_text("ﬁle ①") == "file 1"
    # A decomposed accent and a composed one are the same text.
    assert clean_text("cafe\u0301") == "caf\u00e9"


def test_clean_text_removes_what_cannot_be_seen():
    invisible = [
        "\u200b",  # zero-width space
        "\u200c",  # zero-width non-joiner
        "\u200d",  # zero-width joiner
        "\u2060",  # word joiner
        "\ufeff",  # byte-order mark
        "\xad",  # soft hyphen
        "\u200e",  # left-to-right mark
        "\u200f",  # right-to-left mark
        "\u202a",  # the bidirectional embeddings, overrides and isolates
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
        "\u061c",  # Arabic letter mark
        "\U000e0001",  # tag characters
        "\U000e0041",
        "\U000e007f",
        "\U000e0100",  # a supplementary variation selector
        "\u034f",  # combining grapheme joiner
        "\u115f",  # Hangul fillers
        "\u3164",
        "\u180e",  # Mongolian vowel separator
        "\x80",  # C1 controls
        "\x9b",
        "\x9f",
    ]
    for character in invisible:
        assert clean_text(f"a{character}b") == "ab", f"U+{ord(character):04X}"
    assert clean_text("".join(invisible)) == ""
    # Every format character there is, not just the ones listed here.
    for code in range(0x110000):
        if unicodedata.category(chr(code)) == "Cf":
            assert clean_text(f"a{chr(code)}b") == "ab", f"U+{code:04X}"


def test_clean_text_turns_unusual_line_breaks_into_newlines():
    assert clean_text("a\x85b\u2028c\u2029d") == "a\nb\nc\nd"


def test_clean_text_is_idempotent():
    messy = "\uff21\u200b\uff22\u202e \ufb01 \x85 \U000e0041 \u338f \u2460"
    once = clean_text(messy)
    assert clean_text(once) == once and unicodedata.is_normalized("NFKC", once)
