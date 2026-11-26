"""The key file for the argument digests in the audit log (ADR-0018).

An audit record holds an HMAC-SHA256 of a tool call's arguments instead of
the arguments (:func:`vanthor.memory.audit.arguments_digest`). This module
keeps the key.

**Where the key lives, and why there.** In a file next to the database
(``vanthor.db.audit-key``), readable by its owner only, and deliberately
*not* in the database:

* Whoever is handed the log (a copy of the database, the output of
  ``vanthor audit list --json``) is not thereby handed the key. A key in a
  table of the same file would travel with every copy and protect nothing.
* The log can't be deleted from. The key can. Deleting the key file makes
  every digest made with it unlinkable to any arguments, for good, without
  touching a record or the chain. That is the one way to "forget" what the
  log could confirm, and it is a feature: the next audited run makes a new
  key.

**What the key is not.** It is not part of the hash chain and it protects
nothing against the account's owner or an enabled plugin, who can read the
file. It keeps a digest from being reversed by someone who has the log and
not the file.

It is in ``cli`` because it opens a file: below the CLI, only the SQLite
adapters touch the disk, and the runtime is handed the key as bytes.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
from pathlib import Path

from vanthor.core.errors import StorageError
from vanthor.memory.audit import ARGUMENT_KEY_BYTES

KEY_FILE_SUFFIX = ".audit-key"
_KEY_TEXT = re.compile(r"^[0-9a-f]{64}$")


def argument_key_path(database: Path) -> Path:
    """The key file that belongs to the database at ``database``."""
    return database.with_name(database.name + KEY_FILE_SUFFIX)


def load_argument_key(database: Path) -> bytes:
    """The key for the database at ``database``, created if it has none.

    Two processes that start together end up with the same key: the file is
    written completely under another name and then *linked* into place, which
    fails if the name exists, and the loser reads the winner's file.
    """
    path = argument_key_path(database)
    try:
        existing = _read(path)
        if existing is not None:
            return existing
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = secrets.token_bytes(ARGUMENT_KEY_BYTES)
        temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                handle.write(key.hex() + "\n")
            try:
                os.link(temporary, path)
            except FileExistsError:
                winner = _read(path)
                if winner is None:  # pragma: no cover - it exists: link just said so
                    raise StorageError(f"the audit key file {path} disappeared") from None
                return winner
        finally:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
        return key
    except OSError as exc:
        raise StorageError(
            f"the audit key file {path} can't be read or created: {exc.strerror or exc}"
        ) from exc


def _read(path: Path) -> bytes | None:
    try:
        text = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        text = ""
    if _KEY_TEXT.fullmatch(text) is None:
        raise StorageError(
            f"the audit key file {path} does not hold a key. Delete it to start with a new "
            "key: the argument digests already in the audit log then can't be matched to "
            "anything any more"
        )
    return bytes.fromhex(text)
