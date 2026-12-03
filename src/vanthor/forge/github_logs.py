"""Fetching the end of a failed CI job's log (ADR-0022, section 21.4):
**the one place VANTHOR connects to a host that is not** ``api.github.com``
**for Forge, and it does so without the token.**

GitHub does not serve a job's log from its API host. The API call
(``GET .../actions/jobs/{id}/logs``, made by
:class:`vanthor.forge.github.GitHubClient` with the token) answers with a
redirect to a signed, short-lived address on GitHub's log storage. This
module fetches that address. It is kept apart from the client on purpose:

* **No token, no client.** Nothing here is handed one, imports one or
  builds an ``Authorization`` header. The signed address is the only
  credential involved, GitHub made it for this one log, and it expires
  within a minute. It is never printed, stored or put into an error.
* **Only when a person asked.** ``vanthor forge sync ID --logs`` is the
  one caller. Without ``--logs`` a sync speaks to ``api.github.com`` and
  to nothing else, as a push does.
* **Only hosts on a short list** (:data:`LOG_HOST_SUFFIXES`): where
  GitHub stores Actions logs. The address comes out of an answer, which
  is untrusted, so it is taken apart here and refused unless it is HTTPS,
  on port 443, without a user name, and on one of those hosts. Otherwise
  a wrong answer could make this machine fetch any address it can reach.
* **No redirect is followed** from there, the certificate is verified,
  the whole request has one deadline, and at most :data:`MAX_LOG_BYTES`
  are read. A log longer than that is given up: its end would not be
  reached.
* **Nothing is cut here.** The whole log is returned, because this
  module does not know this machine's secrets: a log cut to its last
  bytes before they were taken out could begin with the end of one
  (review of slice 6, L1). The caller cleans all of it and cuts after.

What comes back is **the output of code a model wrote, run on a CI
runner**: untrusted bytes. This module returns them as they are. Cleaning
them of secrets, making them plain and cutting them is
:mod:`vanthor.forge.ci` and the command.
"""

from __future__ import annotations

import http.client
import re
import ssl
import time
from typing import Final
from urllib.parse import urlsplit

from vanthor.forge.github import (
    DEFAULT_TIMEOUT_SECONDS,
    USER_AGENT,
    LogFailed,
    _TimedResponse,
    _within,
)

# Where GitHub stores the logs of Actions jobs: its own Actions hosts, and
# the Azure blob storage its results service signs addresses for. A host
# that is not under one of these is refused (``log_host``): the list is
# widened here, with its test and the ADR, and nowhere else.
LOG_HOST_SUFFIXES: Final[tuple[str, ...]] = (
    ".actions.githubusercontent.com",
    ".blob.core.windows.net",
)
MAX_LOG_BYTES: Final = 4_000_000
MAX_ADDRESS_CHARS: Final = 4_000
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
# A path and a query as they may be written into a request line: visible
# ASCII, no space.
_TARGET = re.compile(r"/[!-~]*")


def log_target(address: str) -> tuple[str, str]:
    """The host and the request target of a log's address, or
    :class:`~vanthor.forge.github.LogFailed` (``log_host``). Nothing of
    the address is in the error: it is a credential."""
    refused = LogFailed("log_host")
    if not isinstance(address, str) or not 0 < len(address) <= MAX_ADDRESS_CHARS:
        raise refused
    try:
        parts = urlsplit(address)
        port = parts.port
    except ValueError:
        raise refused from None
    host = (parts.hostname or "").lower()
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
        or port not in {None, 443}
        or _HOST.fullmatch(host) is None
        or ".." in host
        or not host.endswith(LOG_HOST_SUFFIXES)
        or _TARGET.fullmatch(target) is None
    ):
        raise refused
    return host, target


def log_host(address: str) -> str:
    """The host a log would be fetched from, for the line a person is
    shown before it is. Raises as :func:`log_target` does."""
    return log_target(address)[0]


class HttpsLogFetcher:
    """Fetches the end of one log over HTTPS, from a host
    :func:`log_target` allowed. It has no parameter for a token, a header
    or a proxy."""

    def __init__(self, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout_seconds
        self._tls = ssl.create_default_context()

    def fetch(self, address: str) -> bytes:
        """The log at ``address``, whole (at most :data:`MAX_LOG_BYTES`).
        Raises :class:`~vanthor.forge.github.LogFailed` with one word,
        ``from None``: nothing leads back to the address."""
        host, target = log_target(address)
        deadline = time.monotonic() + self._timeout
        connection = http.client.HTTPSConnection(
            host, 443, timeout=self._timeout, context=self._tls
        )
        connection.response_class = type("_Timed", (_TimedResponse,), {"deadline": deadline})
        try:
            connection.connect()
            _within(connection.sock, deadline)
            connection.request(
                "GET",
                target,
                headers={"User-Agent": USER_AGENT, "Accept": "text/plain", "Connection": "close"},
            )
            with connection.getresponse() as response:
                if response.status != 200:
                    # Also a redirect: never followed.
                    raise LogFailed("log_unavailable")
                pieces: list[bytes] = []
                size = 0
                while True:
                    if time.monotonic() > deadline:
                        raise LogFailed("timeout")
                    chunk = response.read1(65_536)
                    if not chunk:
                        return b"".join(pieces)
                    size += len(chunk)
                    if size > MAX_LOG_BYTES:
                        raise LogFailed("log_too_large")
                    pieces.append(chunk)
        except LogFailed:
            raise
        except ssl.SSLError:
            raise LogFailed("tls") from None
        except TimeoutError:
            raise LogFailed("timeout") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise LogFailed("network") from None
        finally:
            connection.close()
