"""Reading one named variable from a ``.env`` file by hand
(:mod:`vanthor.config.envfile`, ADR-0022 section 20.3).

Every file is written as bytes, so that what is read is what the test
wrote on every platform. Nothing here reads the real environment.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.forge_helpers import LINKS
from vanthor.config import envfile
from vanthor.config.envfile import MAX_ENV_FILE_BYTES, EnvFileError, read_variable

NAME = "VANTHOR_SANDBOX_TOKEN"
VALUE = "github_pat_" + "ZQ9xTOKENvalueZQ9x" * 3


def env(tmp_path: Path, content: bytes) -> Path:
    path = tmp_path / ".env"
    path.write_bytes(content)
    return path


def test_the_named_variable_is_read_and_nothing_else_is_touched(tmp_path, monkeypatch):
    monkeypatch.delenv(NAME, raising=False)
    monkeypatch.delenv("OTHER", raising=False)
    path = env(tmp_path, f"# a comment\nOTHER=1\n\n{NAME}={VALUE}\nLAST=x\n".encode())
    assert read_variable(path, NAME) == VALUE
    # A reader of one line, not a loader: the environment is as it was.
    assert NAME not in os.environ and "OTHER" not in os.environ


@pytest.mark.parametrize(
    "line",
    [
        f"{NAME}={VALUE}",
        f"{NAME} = {VALUE}",
        f"  {NAME}={VALUE}  ",
        f'{NAME}="{VALUE}"',
        f"{NAME}='{VALUE}'",
        f"{NAME}=\t{VALUE}\t",
    ],
)
def test_the_forms_of_one_plain_line(tmp_path, line):
    assert read_variable(env(tmp_path, line.encode() + b"\n"), NAME) == VALUE


def test_a_file_as_an_editor_on_windows_writes_it(tmp_path):
    """A byte-order mark first, and CRLF line endings."""
    content = b"\xef\xbb\xbf" + f"OTHER=1\r\n{NAME}={VALUE}\r\n".encode()
    assert read_variable(env(tmp_path, content), NAME) == VALUE
    first = b"\xef\xbb\xbf" + f"{NAME}={VALUE}\r\nOTHER=1\r\n".encode()
    assert read_variable(env(tmp_path, first), NAME) == VALUE


def test_a_last_line_without_an_ending(tmp_path):
    assert read_variable(env(tmp_path, f"{NAME}={VALUE}".encode()), NAME) == VALUE


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"OTHER=1\n",
        # Not this name: a comment, a longer name, a shell's `export`.
        f"# {NAME}={VALUE}\n".encode(),
        f"{NAME}_OLD={VALUE}\n".encode(),
        f"export {NAME}={VALUE}\n".encode(),
        # Set to nothing.
        f"{NAME}=\n".encode(),
        f'{NAME}=""\n'.encode(),
    ],
)
def test_a_file_that_does_not_set_the_name_gives_none(tmp_path, content):
    assert read_variable(env(tmp_path, content), NAME) is None


def test_no_file_gives_none(tmp_path):
    assert read_variable(tmp_path / ".env", NAME) is None


@pytest.mark.parametrize(
    "value",
    [
        "two words",
        "$OTHER",
        "${OTHER}",
        "$(whoami)",
        "`whoami`",
        "back\\slash",
        "value # a comment",
        'half"quoted',
        "'unbalanced",
        "\"mixed'",
        "café",
        "zero​width",
        "semi;colon",
        "a&b",
        "a|b",
        "a<b",
        "tab\tinside",
    ],
)
def test_a_value_that_would_need_a_shell_is_refused_and_never_quoted(tmp_path, value):
    path = env(tmp_path, f"{NAME}={value}\n".encode())
    with pytest.raises(EnvFileError) as caught:
        read_variable(path, NAME)
    said = str(caught.value)
    assert "expands nothing" in said
    # The sentence names the file and the variable, and nothing of the line.
    assert value not in said and "whoami" not in said and "OTHER" not in said


def test_nothing_is_expanded_or_executed(tmp_path, monkeypatch):
    """The same lines, with the thing they would expand to in place: the
    value that comes back is never the expansion."""
    monkeypatch.setenv("OTHER", VALUE)
    for value in ("$OTHER", "${OTHER}", "$(printf x)"):
        with pytest.raises(EnvFileError):
            read_variable(env(tmp_path, f"{NAME}={value}\n".encode()), NAME)


def test_a_name_set_twice_is_refused(tmp_path):
    path = env(tmp_path, f"{NAME}={VALUE}\n{NAME}=another\n".encode())
    with pytest.raises(EnvFileError, match="more than once") as caught:
        read_variable(path, NAME)
    assert VALUE not in str(caught.value) and "another" not in str(caught.value)


def test_a_line_about_another_name_is_not_even_looked_at(tmp_path):
    """Whatever the other lines hold (a value this reader would refuse, a
    line that is no assignment), they are not this name's line."""
    content = f'OTHER=$(rm -rf /)\nBROKEN "quote\n=nothing\n{NAME}={VALUE}\n'.encode()
    assert read_variable(env(tmp_path, content), NAME) == VALUE


def test_a_file_that_is_not_text_or_too_large_is_refused(tmp_path):
    with pytest.raises(EnvFileError, match="not UTF-8"):
        read_variable(env(tmp_path, b"\xff\xfe" + f"{NAME}={VALUE}\n".encode("utf-16-le")), NAME)
    big = f"{NAME}={VALUE}\n".encode() + b"#" * MAX_ENV_FILE_BYTES
    with pytest.raises(EnvFileError, match="too large") as caught:
        read_variable(env(tmp_path, big), NAME)
    assert VALUE not in str(caught.value)


def test_a_file_the_system_hands_over_in_pieces_is_read_to_its_end(tmp_path, monkeypatch):
    """``os.read`` may give less than was asked for. The name is on the
    last line, far past the first piece."""
    real = os.read
    calls: list[int] = []

    def short(descriptor: int, amount: int) -> bytes:
        calls.append(amount)
        return real(descriptor, min(amount, 7))

    monkeypatch.setattr(envfile.os, "read", short)
    content = b"# a comment\n" * 40 + f"OTHER=1\n{NAME}={VALUE}\n".encode()
    assert read_variable(env(tmp_path, content), NAME) == VALUE
    assert len(calls) > len(content) // 7
    # And the bound still holds when the file comes in pieces, for a file
    # that grew after it was looked at.
    small = os.lstat(env(tmp_path, b"X=1\n"))
    path = env(tmp_path, f"{NAME}={VALUE}\n".encode() + b"#" * MAX_ENV_FILE_BYTES)
    monkeypatch.setattr(envfile.os, "lstat", lambda _path: small)
    monkeypatch.setattr(envfile.os, "read", lambda d, n: real(d, min(n, 4096)))
    with pytest.raises(EnvFileError, match="too large") as caught:
        read_variable(path, NAME)
    assert VALUE not in str(caught.value)


def test_a_directory_in_the_files_place_is_refused(tmp_path):
    (tmp_path / ".env").mkdir()
    with pytest.raises(EnvFileError, match="not a file"):
        read_variable(tmp_path / ".env", NAME)


@pytest.mark.skipif(not LINKS, reason="this platform or account can't make a symbolic link")
def test_a_link_in_the_files_place_is_not_followed(tmp_path):
    real = tmp_path / "elsewhere"
    real.write_bytes(f"{NAME}={VALUE}\n".encode())
    os.symlink(real, tmp_path / ".env")
    with pytest.raises(EnvFileError, match="link"):
        read_variable(tmp_path / ".env", NAME)


@pytest.mark.parametrize("name", ["", "has space", "A=B", "1FIRST", "a-b"])
def test_only_a_variables_name_is_looked_for(tmp_path, name):
    with pytest.raises(EnvFileError, match="not a variable's name"):
        read_variable(env(tmp_path, b"X=1\n"), name)


def test_only_two_modules_read_a_dot_env_file():
    """Settings are not loaded from ``.env``: the one reader is called by
    the command that pushes, and since ADR-0024 (section 4.4, decision 33)
    by the one function that reads an endpoint's key for a typed command.
    ``tests/security/test_compat_gate.py`` holds what that second caller may
    do, and that the worker is not it."""
    source = Path(__file__).resolve().parents[2] / "src" / "vanthor"
    users = sorted(
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if "envfile" in path.read_text(encoding="utf-8") and path.name != "envfile.py"
    )
    assert users == ["cli/endpoints.py", "cli/forge.py"]
    code = (source / "config" / "envfile.py").read_text(encoding="utf-8")
    body = code[code.index('"""', 3) :]
    for word in ("os.environ", "putenv", "expandvars", "shlex", "print(", "eval", "exec("):
        assert word not in body, word
