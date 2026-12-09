"""Reading the gateway's JSON configuration files (price table, routes).

Both files are written by the person running VANTHOR, never by a model, but
they are still parsed defensively: a size cap, strict JSON, no key written
twice in one object, and every problem
reported as a :class:`~vanthor.core.errors.ConfigurationError` that names the
file, so a typo fails at startup with a message that says where to look.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

from pydantic import ValidationError

from vanthor.core.errors import ConfigurationError
from vanthor.gateway.adapter_support import clip_detail

MAX_CONFIG_BYTES = 1024 * 1024


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not valid JSON")


class _DuplicateKey(ValueError):
    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """One JSON object, refused if it names a key twice.

    ``json.loads`` keeps the last of two equal keys and says nothing. In a
    routes file that is a chain a person wrote and that silently is not
    there, and in a price table a price nobody reads: two answers to "which
    hosts may read this text" or "what does this cost", and the file's
    author believes the wrong one (ADR-0024, decision 27).
    """
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise _DuplicateKey(key)
        found[key] = value
    return found


def read_json_object(path: Path, what: str, *, name_keys: bool = True) -> dict[str, Any]:
    """Read ``path`` as a JSON object. ``what`` names the file in errors.

    A key that is written twice in one object, at any depth, is refused.
    With ``name_keys=False`` the message does not say which key: the
    endpoints file is read that way, because a message about it quotes
    nothing its author wrote (ADR-0024, decisions 34 and 50).

    Numbers with a decimal point are parsed as :class:`~decimal.Decimal`, not
    ``float``. A price written as ``0.15`` in the file is then exactly 0.15,
    where a float would already be 0.1499999999999999944… before any
    arithmetic happened (ADR-0012).
    """
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise ConfigurationError(f"cannot read {what} '{path}': {reason}") from exc
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigurationError(f"{what} '{path}' is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        data = json.loads(
            raw.decode("utf-8"),
            parse_float=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_no_duplicate_keys,
        )
    except _DuplicateKey as exc:
        problem = (
            f"has the key '{clip_detail(exc.key, 64)}' more than once"
            if name_keys
            else "has a key more than once"
        ) + ": the second would silently replace the first"
    except (ValueError, RecursionError):
        problem = "is not valid JSON"
    else:
        problem = ""
    if problem:
        # Raised out here, with nothing chained: a JSONDecodeError keeps the
        # whole text of the file, and a duplicate key's error keeps the key.
        raise ConfigurationError(f"{what} '{path}' {problem}")
    if not isinstance(data, dict):
        raise ConfigurationError(f"{what} '{path}' must contain a JSON object")
    return data


def describe_validation_error(exc: ValidationError) -> str:
    """One line listing where each problem is, without echoing input values."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'file'}: {error['msg']}"
        for error in exc.errors()
    )
