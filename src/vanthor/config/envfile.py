"""Reading **one named variable** from a ``.env`` file, by hand (ADR-0022,
section 20.3).

VANTHOR does not load ``.env`` files: its settings come from the process
environment, and a shell or an IDE loads the file. There is one exception,
and this module is all of it. The token Forge pushes with is a credential
a person would otherwise have to export in every shell they push from, so
``vanthor forge push`` looks for the one variable a person named, first in
the environment and then in the ``.env`` file of the directory the command
is run in.

It is a reader of one line, not a loader:

* **Nothing is put into the environment**, and no other variable of the
  file is read, validated or even parsed. A line that is not about the
  wanted name is skipped whatever it holds.
* **Nothing is executed or expanded.** No ``$NAME``, no backslash escape,
  no command, no ``export``, no continuation line. A value that would need
  any of them is refused: guessing what another program would have made of
  a line is how a secret ends up being something nobody typed.
* **Anything odd is refused**, with a sentence that never quotes the file:
  a link in the file's place, a file that is too large or not UTF-8, the
  name set twice, a value with a space, a quote inside it, or a character
  that is not printable ASCII.
* The value is returned and kept nowhere here. No function of this module
  logs, prints or raises anything that holds it.

No third-party parser: Pydantic is the only runtime dependency (ADR-0001),
and a ``.env`` dialect with expansion is exactly what is not wanted here.

Two functions call this, and tests hold each: ``_token_source`` in
``cli/forge.py`` at the moment of a push or a sync, and since ADR-0024
(section 4.4) ``_key_source`` in ``cli/endpoints.py``, for the key of an
OpenAI-compatible endpoint, only in a command a person typed. The worker
calls neither.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

# A .env file is a few lines. One that is larger is not one.
MAX_ENV_FILE_BYTES = 65_536
# What a value may hold: printable ASCII without a space, a quote, and the
# characters a shell or a dotenv dialect would act on ($ ` \ #).
_VALUE = re.compile(r"[A-Za-z0-9_\-.~+/=:@%^,]+")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class EnvFileError(ValueError):
    """The file can't be used for the wanted variable. The message is this
    module's own words and holds nothing of the file's content."""


def read_variable(path: Path, name: str) -> str | None:
    """The value ``path`` gives the variable ``name``, or None when the
    file is not there or does not set it (also when it sets it to
    nothing). Raises :class:`EnvFileError` for anything odd.

    One form of line is read: ``NAME=value``, with nothing but spaces
    around the name, and the value bare or between one pair of matching
    quotes. Lines that are about another name are not looked at.
    """
    if _NAME.fullmatch(name) is None:
        raise EnvFileError("that is not a variable's name")
    try:
        status = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise EnvFileError(f"{path} can't be read") from None
    if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
        raise EnvFileError(f"{path} is a link or not a file: it is not read")
    if status.st_size > MAX_ENV_FILE_BYTES:
        raise EnvFileError(f"{path} is too large to be a .env file: it is not read")
    try:
        # ``O_NOFOLLOW`` where the platform has it: a link put there after
        # the look is not followed either.
        descriptor = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        )
    except OSError:
        raise EnvFileError(f"{path} can't be read") from None
    try:
        # One ``os.read`` may give less than the file holds: read until
        # the end, or until one byte past the bound.
        pieces: list[bytes] = []
        size = 0
        while size <= MAX_ENV_FILE_BYTES:
            piece = os.read(descriptor, MAX_ENV_FILE_BYTES + 1 - size)
            if not piece:
                break
            pieces.append(piece)
            size += len(piece)
        raw = b"".join(pieces)
    except OSError:
        raise EnvFileError(f"{path} can't be read") from None
    finally:
        os.close(descriptor)
    if len(raw) > MAX_ENV_FILE_BYTES:
        raise EnvFileError(f"{path} is too large to be a .env file: it is not read")
    try:
        # ``utf-8-sig``: an editor on Windows may put a byte-order mark first.
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise EnvFileError(f"{path} is not UTF-8 text: it is not read") from None
    found: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        key, separator, value = line.partition("=")
        if not separator or key.strip() != name:
            continue
        found.append(value.strip(" \t"))
    if not found:
        return None
    if len(found) > 1:
        raise EnvFileError(f"{path} sets {name} more than once: it is not read")
    value = found[0]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1]
    if not value:
        return None
    if _VALUE.fullmatch(value) is None:
        raise EnvFileError(
            f"the value {path} gives {name} holds a space, a quote or a character that would "
            "need a shell to read ($, `, \\, #): VANTHOR expands nothing and does not read it. "
            f"Write the line as {name}=value"
        )
    return value
