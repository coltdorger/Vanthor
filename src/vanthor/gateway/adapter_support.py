"""Helpers every provider adapter shares (ADR-0011).

These encode the parts of the provider contract that would otherwise be
re-decided, slightly differently, in each adapter: which HTTP statuses are
worth retrying, what a generated tool-call ID looks like, and how provider
supplied text is made safe to put in an error message.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, NoReturn
from urllib.parse import urlsplit

# Statuses that describe a *temporary* condition on the provider's side.
# 408 request timeout, 425 too early, 429 rate limited, 5xx server trouble.
_RETRYABLE_STATUSES = frozenset({408, 425, 429})

MAX_ERROR_DETAIL_CHARS = 300
_ALLOWED_SCHEMES = ("http", "https")


def is_retryable_status(status: int) -> bool:
    """Whether an HTTP status is a transient failure the runtime may retry.

    Everything else in the 4xx range means "the same request will fail the
    same way" (bad credentials, bad request, unknown model), so retrying only
    wastes the retry budget and delays the error the user needs to see.
    """
    return status in _RETRYABLE_STATUSES or 500 <= status <= 599


def normalize_base_url(url: str) -> str:
    """Validate a provider base URL and return it without a trailing slash.

    Raises :class:`ValueError` so it can be used both as a settings validator
    and by an adapter's constructor. Only ``http`` and ``https`` are accepted:
    ``urllib`` can also open ``file:`` and ``ftp:`` URLs, and a configuration
    value must never be able to turn a model call into a local file read.
    """
    candidate = url.strip()
    try:
        parts = urlsplit(candidate)
        _ = parts.port  # reading .port is what validates it
    except ValueError:
        valid = False
    else:
        valid = True
    if not valid:
        # Raised out here and without the parser's own words: those quote
        # part of the address ("Port could not be cast to integer value as
        # '...'"), and an address a person mistyped can hold a key.
        raise ValueError(
            "base URL is not a valid URL (check the port, and the brackets of an IPv6 address)"
        )
    if parts.scheme not in _ALLOWED_SCHEMES:
        raise ValueError("base URL must start with http:// or https://")
    if not parts.hostname:
        raise ValueError("base URL must include a host")
    if parts.username is not None or parts.password is not None:
        # Credentials in a URL end up in logs and error messages.
        raise ValueError("base URL must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("base URL must not contain a query string or fragment")
    return candidate.rstrip("/")


def new_tool_call_id() -> str:
    """Make an ID for a tool call whose provider did not supply one.

    The runtime runs each tool-call ID at most once per execution and pairs
    results with calls by ID, so an ID has to be unique for the whole
    conversation, not just within one response. A random ID keeps that true
    even after a restart or when one adapter instance serves several
    executions, which a per-instance counter would not.
    """
    return f"call_{uuid.uuid4().hex[:24]}"


def clip_detail(text: str, limit: int = MAX_ERROR_DETAIL_CHARS) -> str:
    """Make provider-supplied text safe to embed in an error message.

    Error messages end up in events and logs. Provider text is untrusted, so
    control characters (including newlines, which could forge log lines) are
    replaced with spaces and the length is bounded.
    """
    cleaned = "".join(ch if ch.isprintable() else " " for ch in text)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        return cleaned[: limit - 1] + "…"
    return cleaned


def _reject_constant(name: str) -> NoReturn:
    # Python's json module accepts NaN and Infinity, which are not JSON and
    # which downstream schema validation and re-serialization handle badly.
    raise ValueError(f"non-standard JSON constant {name}")


def strict_json_loads(raw: bytes | str) -> Any:
    """Parse provider-supplied JSON strictly. Raises ``ValueError`` for anything unparsable.

    Shared by every adapter and by the stream accumulator, so "what counts as
    valid JSON from a model" has one definition.
    """
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        return json.loads(text, parse_constant=_reject_constant)
    except RecursionError as exc:  # absurdly deep nesting
        raise ValueError("JSON nesting too deep") from exc
