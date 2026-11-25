"""Reading the gateway's JSON configuration files (price table, routes).

Both files are written by the person running VANTHOR, never by a model, but
they are still parsed defensively: a size cap, strict JSON, and every problem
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

MAX_CONFIG_BYTES = 1024 * 1024


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not valid JSON")


def read_json_object(path: Path, what: str) -> dict[str, Any]:
    """Read ``path`` as a JSON object. ``what`` names the file in errors.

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
        data = json.loads(raw.decode("utf-8"), parse_float=Decimal, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ConfigurationError(f"{what} '{path}' is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ConfigurationError(f"{what} '{path}' must contain a JSON object")
    return data


def describe_validation_error(exc: ValidationError) -> str:
    """One line listing where each problem is, without echoing input values."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'file'}: {error['msg']}"
        for error in exc.errors()
    )
