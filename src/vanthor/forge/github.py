"""Forge's GitHub client: one commit on a branch ``vanthor/...`` and one
draft pull request, over HTTPS, without git (ADR-0022, sections 7, 8 and
20).

**GitHub is the first external system VANTHOR writes to, and it does so
with a credential.** The founder decided both on 2026-12-01 (decisions 2
and 3): a branch and a draft pull request on one throwaway repository, with
a fine-grained token for that one repository. This module is where that
happens, and it is written to be able to do as little else as possible.

* **One host.** :data:`HOST` is a constant. :class:`HttpsTransport` takes
  no host, no URL and no proxy: it opens a TLS connection to
  ``api.github.com``, verified against the system's certificates, and
  nothing else. ``http.client`` follows no redirect and reads no proxy
  variable, so a 3xx is an answer that is refused
  (:data:`~vanthor.memory.forge.PushFailure` ``redirect``), never a hop to
  another host with the token in a header.
* **A literal list of calls** (:data:`CALLS`). Every request goes through
  :meth:`GitHubClient._send`, which refuses a method and path that is not
  on the list. There is **no merge, no delete, no force, no
  ready-for-review, no comment, no review, no label, no reviewer, no
  release, no setting, and nothing that starts, stops or runs a workflow
  again** on it, and so no code here can do any of them.
  ``tests/security/test_forge_push_gate.py`` holds the list: adding a
  call fails it until the list, the test and the ADR agree.
* **Only refs under** ``refs/heads/vanthor/``. The call that creates a
  ref and the one that moves one (slice 6: a fix round's commit) are
  handed a branch this module checks itself, whatever its caller checked.
  Never the base branch. A ref is moved **forward only**: the request
  says ``force: false`` in the one place that builds it, the new commit's
  only parent is the commit VANTHOR pushed before, and a branch that is
  anywhere else is left alone (``branch_moved``).
* **CI results are read, never caused** (slice 6, founder decision 1:
  tests run on GitHub's CI only). Three GET calls of the Actions API read
  the workflow runs of a commit, a run's jobs, and where a job's log can
  be fetched. They need the token's ``Actions: read`` and nothing more.
  The check-runs API is not used: a fine-grained personal access token
  can't be given the ``Checks`` permission it asks for.
* **A pull request is opened as a draft**, with ``draft: true`` written in
  the one place that builds the request, and nothing here can mark it
  ready.
* **Everything GitHub answers is untrusted.** Each answer is parsed as
  JSON of a bounded size, and each field that is used is checked for its
  shape (a commit is 40 hexadecimal characters, a number is a number).
  A blob GitHub says it stored is compared with the git blob ID worked out
  here from the bytes that were sent; a commit and a pull request that are
  found on GitHub are compared with what this push would have made.
  GitHub's own words (the ``message`` of an error) are kept apart as
  :attr:`GitHubError.said`, cut short and cleaned of the token, for a
  person to read as what GitHub said and never as what happened.
* **The token** is handed to :class:`GitHubClient` by the one command
  that reads it (``cli/forge.py``) and is put in one header of each
  request. It is in no error, no ``repr`` and no return value. An
  exception raised here carries no cause: a traceback leads to no request.

**How a push goes** (:func:`push`). First it reads: the repository (it
must be private and the one that was named), the base branch, the base
commit and its tree. Each file the change set changed must be, in the base
commit on GitHub, exactly what the change set recorded before its first
write (a git blob ID is the SHA-1 of a short header and the file's bytes,
which Python can compute): so the checkout was clean, and the diff a
person was shown is the diff GitHub will show. Only then it writes: a blob
per file, one tree, one commit whose only parent is the base commit, the
branch, and the draft pull request.

**A job's log is not on this host.** GitHub answers the log call with a
redirect to a signed address on its log storage. This module returns that
address to its caller and never connects to it: the one connection it
opens is to :data:`HOST`. :mod:`vanthor.forge.github_logs` fetches it,
without the token, only from hosts on its own short list, and only when a
person asked for logs (``forge sync --logs``).

**It can be run again.** Blobs and trees are named by their content, so
sending them twice changes nothing. A branch that is there already is
used if, and only if, its commit has the base commit as its only parent
and the tree this push makes; a pull request that is there already for
the branch is used if it is of that commit and against the base branch.
Anything else is refused (``branch_exists``, ``pull_mismatch``): this
module never moves or deletes what it finds.

This module is in ``forge/``, so it imports ``memory`` and ``core`` only,
and only ``cli/forge.py`` calls it. No tool and no model can cause a call
here: nothing in a run is handed this module, a client or the token.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import re
import ssl
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from vanthor.core.errors import VanthorError
from vanthor.memory.forge import (
    FINE_GRAINED_TOKEN_PATTERN,
    GIT_SHA_PATTERN,
    PUSH_BRANCH_PREFIX,
    PushFailure,
    fenced,
    plain_title,
    why_not_github,
    why_not_path,
)

# The one host, and the one port. Not a setting: a configuration value must
# never be able to send the token anywhere else.
HOST: Final = "api.github.com"
PORT: Final = 443
API_VERSION: Final = "2022-11-28"
USER_AGENT: Final = "vanthor-forge"
DEFAULT_TIMEOUT_SECONDS: Final = 30.0
# GitHub's own bound on a recursive tree is 7 MB. Nothing larger is read.
MAX_RESPONSE_BYTES: Final = 8_000_000
# How much of what GitHub said about an error a person is shown.
MAX_SAID_CHARS: Final = 200
REDACTED: Final = "[token removed]"

# Every call this module can make: the method, and the path with its
# places. Read a repository, a ref, a commit and a tree; create a blob, a
# tree, a commit and a ref; read the pull requests of a branch; create a
# pull request. And since slice 6: read the workflow runs of a commit, the
# jobs of a run and the address of a job's log (GET, the Actions API),
# and move a ref of VANTHOR's own forward (the one PATCH: a fix round's
# commit). Each was added by the slice that needed it, here and in the
# test that holds this list.
CALLS: Final[tuple[tuple[str, str], ...]] = (
    ("GET", "/repos/{owner}/{repo}"),
    ("GET", "/repos/{owner}/{repo}/git/ref/heads/{branch}"),
    ("GET", "/repos/{owner}/{repo}/git/commits/{sha}"),
    ("GET", "/repos/{owner}/{repo}/git/trees/{sha}?recursive=1"),
    ("POST", "/repos/{owner}/{repo}/git/blobs"),
    ("POST", "/repos/{owner}/{repo}/git/trees"),
    ("POST", "/repos/{owner}/{repo}/git/commits"),
    ("POST", "/repos/{owner}/{repo}/git/refs"),
    ("GET", "/repos/{owner}/{repo}/pulls?head={owner}:{branch}&state=all&per_page=10"),
    ("POST", "/repos/{owner}/{repo}/pulls"),
    ("GET", "/repos/{owner}/{repo}/actions/runs?head_sha={sha}&per_page=30"),
    ("GET", "/repos/{owner}/{repo}/actions/runs/{run}/jobs?filter=latest&per_page=50"),
    ("GET", "/repos/{owner}/{repo}/actions/jobs/{job}/logs"),
    ("PATCH", "/repos/{owner}/{repo}/git/refs/heads/{branch}"),
)
# How much of a commit's CI is read. More workflow runs than a page holds
# is refused (``too_many_runs``): a result worked out from a part of them
# could say "passed" about a commit with a failed run.
MAX_RUNS: Final = 30
MAX_JOBS: Final = 50
# How many failed runs' jobs are listed, how many failed jobs are named,
# how many steps of one, and how long a name from GitHub may be.
MAX_FAILED_RUNS: Final = 5
MAX_FAILED_JOBS: Final = 10
MAX_FAILED_STEPS: Final = 10
MAX_NAME_CHARS: Final = 100
# How many failed jobs' logs are fetched in one sync.
MAX_LOGS: Final = 3
# How a workflow run or a job that completed may have ended, as GitHub
# documents it. Anything else is ``unknown``, and counts as not passed.
_PASSED: Final = frozenset({"success", "skipped", "neutral"})
_NOT_PASSED: Final = frozenset(
    {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"}
)

_SHA = re.compile(GIT_SHA_PATTERN[1:-1])
# A branch as it may stand in a URL path here: plain characters only.
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
# The modes of a file in a git tree that this module goes on from: a
# regular file, and one that may be executed. Not a link (120000) and not
# a submodule (160000).
_TOKEN = re.compile(FINE_GRAINED_TOKEN_PATTERN[1:-1])
_FILE_MODES = frozenset({"100644", "100755"})
_NEW_FILE_MODE = "100644"


def git_blob_id(data: bytes) -> str:
    """The ID git gives a file with these bytes: the SHA-1 of the header
    ``blob <length>\\0`` and the bytes. Not a security hash here: it is
    the name GitHub knows the content by, compared to find a difference."""
    header = b"blob " + str(len(data)).encode("ascii") + b"\0"
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


# ---------------------------------------------------------------- the transport
@dataclass(frozen=True)
class Reply:
    """One answer: the status, the headers by their names in lower case,
    and the body, already cut off at :data:`MAX_RESPONSE_BYTES` + 1."""

    status: int
    headers: Mapping[str, str]
    body: bytes


class TransportFailed(Exception):
    """No answer could be read. Carries one word and nothing of the
    request: not a header, not a path."""

    def __init__(self, reason: PushFailure) -> None:
        super().__init__(reason)
        self.reason: PushFailure = reason


class Transport(Protocol):
    """What the client needs to send one request. The real one is
    :class:`HttpsTransport`. A test hands in a fake GitHub."""

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes | None) -> Reply:
        """Send one request to GitHub's API and read the answer. Raises
        :class:`TransportFailed`."""
        ...


class _DeadlineReader(io.RawIOBase):
    """What an answer is read through: **every** ``recv`` is given only
    the time that is left until ``deadline``, so a server that sends a
    byte now and then can't keep a request open past it. The status line
    and the headers are read through this too."""

    def __init__(self, raw: io.RawIOBase, sock: Any, deadline: float) -> None:
        super().__init__()
        self._raw = raw
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        _within(self._sock, self._deadline)
        return self._raw.readinto(buffer)

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


def _within(sock: Any, deadline: float) -> None:
    """Give ``sock``'s next operation the time left until ``deadline``.
    Raises :class:`TimeoutError` if none is."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    sock.settimeout(left)


class _TimedResponse(http.client.HTTPResponse):
    """An answer whose every read is bounded by :attr:`deadline`: the
    file ``http.client`` reads from is put behind a
    :class:`_DeadlineReader`. A class per request carries the deadline
    (``http.client`` builds the response itself, from the socket)."""

    deadline: float = 0.0

    def __init__(self, sock: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        # The raw file of the socket is kept (it is what keeps the socket
        # open for this answer) and read only through the deadline.
        raw = self.fp.detach()
        self.fp = io.BufferedReader(_DeadlineReader(raw, sock, self.deadline))


class HttpsTransport:
    """HTTPS to ``api.github.com``, and to nothing else.

    It has no parameter for a host, a URL or a proxy. The certificate is
    verified with the host's name against the certificates
    ``ssl.create_default_context`` loads: the system's store, **and what
    the variables SSL_CERT_FILE and SSL_CERT_DIR of the person's
    environment name**, as for every program that uses OpenSSL (ADR-0022,
    decision 122). No redirect is followed: ``http.client`` returns a 3xx
    like any other status, and the client refuses it.

    **One request has one deadline** (``timeout_seconds`` from its
    start), for the whole of it: sending, the status line, the headers
    and the body. Before each read the socket's timeout is set to what is
    left, so an answer that drips is given up at the deadline and not a
    timeout later for each byte. Connecting is bounded by the same number
    of seconds for each address the host's name has.
    """

    def __init__(self, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout_seconds
        self._tls = ssl.create_default_context()

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes | None) -> Reply:
        deadline = time.monotonic() + self._timeout
        connection = http.client.HTTPSConnection(
            HOST, PORT, timeout=self._timeout, context=self._tls
        )
        connection.response_class = type("_Timed", (_TimedResponse,), {"deadline": deadline})
        try:
            connection.connect()
            _within(connection.sock, deadline)
            connection.request(method, path, body=body, headers=dict(headers))
            with connection.getresponse() as response:
                chunks: list[bytes] = []
                size = 0
                # In pieces of whatever has arrived (``read1``: one read of
                # the socket, never a wait until a piece is full), so that
                # an answer that never ends is given up at the bound, and
                # one that drips at the deadline: each read is given the
                # time that is left (:class:`_DeadlineReader`).
                while size <= MAX_RESPONSE_BYTES:
                    if time.monotonic() > deadline:
                        raise TransportFailed("timeout")
                    chunk = response.read1(min(65_536, MAX_RESPONSE_BYTES + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                found = {name.lower(): value for name, value in response.getheaders()}
                return Reply(status=response.status, headers=found, body=b"".join(chunks))
        except TransportFailed:
            raise
        # Each failure becomes one word. ``from None``: what http.client
        # and ssl raise is not kept, so nothing leads back to the request.
        except ssl.SSLError:
            raise TransportFailed("tls") from None
        except TimeoutError:
            raise TransportFailed("timeout") from None
        except (OSError, http.client.HTTPException):
            raise TransportFailed("network") from None
        except ValueError:
            # http.client refuses a header or a path it can't write.
            raise TransportFailed("invalid_response") from None
        finally:
            connection.close()


# ---------------------------------------------------------------- the client
class GitHubError(VanthorError):
    """A call to GitHub did not do what it was for.

    ``reason`` is one word of a fixed set, ``step`` the step of the push,
    ``status`` the HTTP status or 0. ``message`` is the harness's words.
    ``said`` is what GitHub wrote about it, cut short and cleaned of the
    token: **untrusted text**, to be shown as what GitHub said."""

    code = "forge_github"

    def __init__(
        self, reason: PushFailure, step: str, message: str, *, status: int = 0, said: str = ""
    ) -> None:
        super().__init__(message)
        self.reason: PushFailure = reason
        self.step = step
        self.status = status
        self.said = said


_STATUS_WORDS: Final[Mapping[int, tuple[PushFailure, str]]] = {
    401: (
        "unauthorized",
        "GitHub did not accept the token (401): it is wrong, was revoked or has expired",
    ),
    403: (
        "forbidden",
        "GitHub refused the call (403): the token does not have the permission it needs "
        "for this repository",
    ),
    404: (
        "not_found",
        "GitHub found nothing there (404): what was asked for does not exist, or the token "
        "can't see it",
    ),
    409: ("unprocessable", "GitHub could not do that as things are there (409)"),
    422: ("unprocessable", "GitHub would not take that as it was sent (422)"),
    429: ("rate_limited", "GitHub is limiting requests (429): try again later"),
}


class GitHubClient:
    """The calls of :data:`CALLS` for one repository, with one token.

    Built by ``cli/forge.py`` for one command and dropped after it. The
    token is held for the life of this object and written into one header
    of each request. It is never returned, logged or put into an error.
    """

    def __init__(self, transport: Transport, *, token: str, owner: str, repo: str) -> None:
        problem = why_not_github(owner, repo)
        if problem is not None:
            raise ValueError(problem)
        if _TOKEN.fullmatch(token) is None:
            # Checked here too, whatever the caller checked: a fine-grained
            # token, which is plain ASCII letters, digits and underscores.
            # A value with a line break in it would be a second header,
            # and one outside latin-1 could not be written as a header.
            raise ValueError("a token is one fine-grained GitHub token")
        self._transport = transport
        self._token = token
        self._owner = owner
        self._repo = repo

    def __repr__(self) -> str:
        return f"GitHubClient({self._owner}/{self._repo})"

    @property
    def slug(self) -> str:
        return f"{self._owner}/{self._repo}"

    def _clean(self, text: str) -> str:
        """``text`` from GitHub with the token taken out, as it is and as
        base64 writes it in a ``Basic`` header: an answer that echoes the
        request must not carry it into a message."""
        encoded = base64.b64encode(self._token.encode("utf-8")).decode("ascii").rstrip("=")
        for form in (self._token, encoded):
            text = text.replace(form, REDACTED)
        return text

    def _call(
        self,
        step: str,
        method: str,
        template: str,
        *,
        body: Mapping[str, object] | None = None,
        absent_ok: bool = False,
        **places: str,
    ) -> Any:
        """One request, and its answer as parsed JSON. None for a 404 where
        ``absent_ok`` says that "not there" is an answer. Everything else
        that is not a 2xx raises :class:`GitHubError`."""
        reply = self._send(step, method, template, body=body, **places)
        status = reply.status
        if 200 <= status <= 299:
            try:
                return json.loads(reply.body.decode("utf-8"))
            except (ValueError, RecursionError):
                # RecursionError: an answer nested thousands deep.
                raise GitHubError(
                    "invalid_response", step, "GitHub's answer could not be read", status=status
                ) from None
        if status == 404 and absent_ok:
            return None
        raise self._refusal(step, reply)

    def _send(
        self,
        step: str,
        method: str,
        template: str,
        *,
        body: Mapping[str, object] | None = None,
        **places: str,
    ) -> Reply:
        """One request, and its answer as it came, of a bounded size.

        The method and the path's template must be an entry of
        :data:`CALLS`: this is the one place a request is made, so it is
        the one place that has to refuse.
        """
        if (method, template) not in CALLS:
            raise GitHubError("http_error", step, "that is not a call VANTHOR makes to GitHub")
        path = template.format(owner=self._owner, repo=self._repo, **places)
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
            "Connection": "close",
            **({} if data is None else {"Content-Type": "application/json"}),
        }
        try:
            reply = self._transport.send(method, path, headers, data)
        except TransportFailed as exc:
            words = {
                "timeout": "GitHub did not answer in time",
                "tls": "the connection to GitHub could not be verified (TLS): nothing was sent",
            }.get(exc.reason, "GitHub could not be reached")
            raise GitHubError(exc.reason, step, words) from None
        if len(reply.body) > MAX_RESPONSE_BYTES:
            raise GitHubError("too_large", step, "GitHub's answer was too large to read")
        return reply

    def _refusal(self, step: str, reply: Reply) -> GitHubError:
        """What an answer that is not the one a call was made for comes
        to: one word, the harness's sentence, and GitHub's own words kept
        apart."""
        status = reply.status
        said = self._said(reply.body)
        if 300 <= status <= 399:
            # Never followed: the next request would carry the token to
            # wherever the answer points.
            return GitHubError(
                "redirect",
                step,
                f"GitHub answered with a redirect ({status}), which VANTHOR never follows: "
                "the repository may have been renamed or moved. Link it again by its "
                "current name",
                status=status,
            )
        limited = reply.headers.get("x-ratelimit-remaining") == "0" or (
            "retry-after" in reply.headers
        )
        if status in {403, 429} and limited:
            reason, words = _STATUS_WORDS[429]
        elif status in _STATUS_WORDS:
            reason, words = _STATUS_WORDS[status]
        elif 500 <= status <= 599:
            reason, words = "server_error", f"GitHub failed ({status}): try again later"
        else:
            reason, words = "http_error", f"GitHub answered {status}"
        return GitHubError(reason, step, words, status=status, said=said)

    def _said(self, body: bytes) -> str:
        """The ``message`` of an error GitHub answered with, or ``""``.
        Cleaned of the token, on one line, cut short. Untrusted."""
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            return ""
        message = parsed.get("message") if isinstance(parsed, dict) else None
        if not isinstance(message, str):
            return ""
        # On one line first, then the token out, then the cut: nothing
        # changes the text after the clean but the cut.
        return self._clean(" ".join(message.split()))[:MAX_SAID_CHARS]

    # ---- reading
    def repository(self, step: str) -> dict[str, Any]:
        return _object(self._call(step, "GET", "/repos/{owner}/{repo}"), step)

    def branch_head(self, step: str, branch: str) -> str | None:
        """The commit a branch is at, or None if there is no such branch."""
        if _BRANCH.fullmatch(branch) is None or ".." in branch:
            raise GitHubError("invalid_response", step, "that is not a branch's name")
        found = self._call(
            step,
            "GET",
            "/repos/{owner}/{repo}/git/ref/heads/{branch}",
            absent_ok=True,
            branch=branch,
        )
        if found is None:
            return None
        answer = _object(found, step)
        target = answer.get("object")
        # The ref must be this branch itself: GitHub answers a name that
        # is only the beginning of others with a list, or with another.
        if answer.get("ref") != f"refs/heads/{branch}" or not isinstance(target, dict):
            raise GitHubError("invalid_response", step, "GitHub's answer names another ref")
        if target.get("type") != "commit":
            raise GitHubError("invalid_response", step, "that branch does not name a commit")
        return _sha(target.get("sha"), step)

    def commit(self, step: str, sha: str) -> tuple[str, tuple[str, ...], str] | None:
        """A commit's tree, its parents and its message, or None if GitHub
        has no such commit."""
        found = self._call(
            step,
            "GET",
            "/repos/{owner}/{repo}/git/commits/{sha}",
            absent_ok=True,
            sha=_sha(sha, step),
        )
        if found is None:
            return None
        answer = _object(found, step)
        tree, parents = answer.get("tree"), answer.get("parents")
        if answer.get("sha") != sha or not isinstance(tree, dict) or not isinstance(parents, list):
            raise GitHubError("invalid_response", step, "GitHub's answer is not that commit")
        message = answer.get("message")
        return (
            _sha(tree.get("sha"), step),
            tuple(
                _sha(parent.get("sha") if isinstance(parent, dict) else None, step)
                for parent in parents
            ),
            message if isinstance(message, str) else "",
        )

    def tree(self, step: str, sha: str) -> dict[str, tuple[str, str, str]]:
        """Every entry of a tree, at any depth: its path, with its mode,
        its type and its ID. Refused if GitHub cut the list."""
        answer = _object(
            self._call(
                step,
                "GET",
                "/repos/{owner}/{repo}/git/trees/{sha}?recursive=1",
                sha=_sha(sha, step),
            ),
            step,
        )
        entries = answer.get("tree")
        if answer.get("truncated") is not False or not isinstance(entries, list):
            raise GitHubError(
                "tree_truncated",
                step,
                "the repository has more files than GitHub lists in one answer: VANTHOR "
                "can't compare the base commit with the change set, and pushes nothing",
            )
        found: dict[str, tuple[str, str, str]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise GitHubError("invalid_response", step, "GitHub's tree could not be read")
            path, mode, kind = entry.get("path"), entry.get("mode"), entry.get("type")
            if not (isinstance(path, str) and isinstance(mode, str) and isinstance(kind, str)):
                raise GitHubError("invalid_response", step, "GitHub's tree could not be read")
            found[path] = (mode, kind, _sha(entry.get("sha"), step))
        return found

    def pulls_of(self, step: str, branch: str) -> list[dict[str, Any]]:
        """The pull requests whose head is ``branch`` of this repository,
        open or not."""
        _pushable(branch, step)
        found = self._call(
            step,
            "GET",
            "/repos/{owner}/{repo}/pulls?head={owner}:{branch}&state=all&per_page=10",
            branch=branch,
        )
        if not isinstance(found, list) or not all(isinstance(one, dict) for one in found):
            raise GitHubError("invalid_response", step, "GitHub's answer could not be read")
        return found

    # ---- reading CI (slice 6): the Actions API, with ``Actions: read``
    def workflow_runs(self, step: str, sha: str) -> list[dict[str, Any]]:
        """Every workflow run GitHub lists for the commit ``sha``. Refused
        if there are more than one answer holds: a result from a part of
        them is not a result."""
        answer = _object(
            self._call(
                step,
                "GET",
                "/repos/{owner}/{repo}/actions/runs?head_sha={sha}&per_page=30",
                sha=_sha(sha, step),
            ),
            step,
        )
        total, runs = answer.get("total_count"), answer.get("workflow_runs")
        if (
            not isinstance(runs, list)
            or not all(isinstance(run, dict) for run in runs)
            or not isinstance(total, int)
            or isinstance(total, bool)
        ):
            raise GitHubError("invalid_response", step, "GitHub's answer could not be read")
        if total > len(runs) or len(runs) > MAX_RUNS:
            raise GitHubError(
                "too_many_runs",
                step,
                f"GitHub lists more than {MAX_RUNS} workflow runs for that commit: VANTHOR "
                "reads no result from a part of them. Look at the pull request on GitHub",
            )
        return runs

    def run_jobs(self, step: str, run_id: int) -> list[dict[str, Any]]:
        """The jobs of a workflow run's latest attempt: at most
        :data:`MAX_JOBS`, which is one answer."""
        answer = _object(
            self._call(
                step,
                "GET",
                "/repos/{owner}/{repo}/actions/runs/{run}/jobs?filter=latest&per_page=50",
                run=str(_number(run_id, step)),
            ),
            step,
        )
        jobs = answer.get("jobs")
        if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
            raise GitHubError("invalid_response", step, "GitHub's answer could not be read")
        return jobs[:MAX_JOBS]

    def log_address(self, step: str, job_id: int) -> str:
        """Where the log of a job can be fetched: the address GitHub
        answers the call with, in a redirect (302). **Returned, never
        followed here**: it is on another host, and this client's token
        goes to one host only. The address is signed and short-lived: a
        credential of its own, for whoever fetches it, and never printed
        or stored."""
        reply = self._send(
            step,
            "GET",
            "/repos/{owner}/{repo}/actions/jobs/{job}/logs",
            job=str(_number(job_id, step)),
        )
        where = reply.headers.get("location", "")
        if reply.status == 302 and where:
            return where
        if 200 <= reply.status <= 299 or reply.status == 302:
            raise GitHubError("invalid_response", step, "GitHub named no address for that log")
        raise self._refusal(step, reply)

    # ---- writing
    def create_blob(self, step: str, data: bytes) -> str:
        """Store a file's bytes, and return the ID GitHub gave them, which
        must be the ID git gives those bytes."""
        answer = _object(
            self._call(
                step,
                "POST",
                "/repos/{owner}/{repo}/git/blobs",
                body={"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"},
            ),
            step,
        )
        stored = _sha(answer.get("sha"), step)
        if stored != git_blob_id(data):
            raise GitHubError(
                "blob_mismatch",
                step,
                "GitHub stored something else than the file that was sent: nothing more is sent",
            )
        return stored

    def create_tree(
        self, step: str, base_tree: str, entries: Sequence[tuple[str, str, str]]
    ) -> str:
        """One tree: ``base_tree`` with each ``(path, mode, blob)`` put in
        its place. Returns its ID."""
        body = {
            "base_tree": _sha(base_tree, step),
            "tree": [
                {"path": path, "mode": mode, "type": "blob", "sha": _sha(blob, step)}
                for path, mode, blob in entries
            ],
        }
        answer = _object(
            self._call(step, "POST", "/repos/{owner}/{repo}/git/trees", body=body), step
        )
        return _sha(answer.get("sha"), step)

    def create_commit(self, step: str, *, message: str, tree: str, parent: str) -> str:
        """One commit with one parent. The author is whoever the token
        belongs to: this module names none."""
        body = {"message": message, "tree": _sha(tree, step), "parents": [_sha(parent, step)]}
        answer = _object(
            self._call(step, "POST", "/repos/{owner}/{repo}/git/commits", body=body), step
        )
        made = _sha(answer.get("sha"), step)
        tree_of, parents = answer.get("tree"), answer.get("parents")
        if (
            not isinstance(tree_of, dict)
            or tree_of.get("sha") != tree
            or not isinstance(parents, list)
            or [one.get("sha") if isinstance(one, dict) else None for one in parents] != [parent]
        ):
            raise GitHubError(
                "commit_mismatch", step, "GitHub made another commit than the one asked for"
            )
        return made

    def create_branch(self, step: str, branch: str, commit: str) -> None:
        """Create ``refs/heads/<branch>`` at ``commit``. **Only a branch
        under** ``vanthor/``, checked here whatever the caller checked.
        A ref that exists is not moved: GitHub answers 422, and that is a
        refusal."""
        _pushable(branch, step)
        answer = _object(
            self._call(
                step,
                "POST",
                "/repos/{owner}/{repo}/git/refs",
                body={"ref": f"refs/heads/{branch}", "sha": _sha(commit, step)},
            ),
            step,
        )
        target = answer.get("object")
        if (
            answer.get("ref") != f"refs/heads/{branch}"
            or not isinstance(target, dict)
            or target.get("sha") != commit
        ):
            raise GitHubError("invalid_response", step, "GitHub made another ref than asked for")

    def move_branch(self, step: str, branch: str, commit: str) -> None:
        """Move ``refs/heads/<branch>`` forward to ``commit`` (slice 6: a
        fix round's commit). **Only a branch under** ``vanthor/``, checked
        here, and **never with force**: the request says so in this one
        place, so GitHub refuses (422) a commit the branch's head is not
        an ancestor of. The caller made ``commit`` with the branch's head
        as its only parent."""
        _pushable(branch, step)
        answer = _object(
            self._call(
                step,
                "PATCH",
                "/repos/{owner}/{repo}/git/refs/heads/{branch}",
                body={"sha": _sha(commit, step), "force": False},
                branch=branch,
            ),
            step,
        )
        target = answer.get("object")
        if (
            answer.get("ref") != f"refs/heads/{branch}"
            or not isinstance(target, dict)
            or target.get("sha") != commit
        ):
            raise GitHubError("invalid_response", step, "GitHub moved the ref somewhere else")

    def open_draft(
        self, step: str, *, branch: str, base: str, title: str, body: str
    ) -> dict[str, Any]:
        """Open one pull request from ``branch`` against ``base``, **as a
        draft**. No reviewer, no label, no assignee and no milestone is
        named, and maintainers are not let in to change the branch."""
        _pushable(branch, step)
        if _BRANCH.fullmatch(base) is None or base.startswith(PUSH_BRANCH_PREFIX):
            raise GitHubError("invalid_response", step, "that is not a base branch")
        return _object(
            self._call(
                step,
                "POST",
                "/repos/{owner}/{repo}/pulls",
                body={
                    "title": title,
                    "head": branch,
                    "base": base,
                    "body": body,
                    "draft": True,
                    "maintainer_can_modify": False,
                },
            ),
            step,
        )


def _object(answer: object, step: str) -> dict[str, Any]:
    if not isinstance(answer, dict):
        raise GitHubError("invalid_response", step, "GitHub's answer could not be read")
    return answer


def _sha(value: object, step: str) -> str:
    """``value`` if it is a git object's ID. Everything that names an
    object is held to this before it is used, or put into a path."""
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise GitHubError("invalid_response", step, "GitHub's answer names no git object")
    return value


def _number(value: object, step: str) -> int:
    """``value`` if it is an ID as GitHub numbers runs and jobs: a
    positive integer. Held to this before it is put into a path."""
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value < 2**62:
        raise GitHubError("invalid_response", step, "GitHub's answer names no run or job")
    return value


def plain_name(value: object) -> str:
    """A name GitHub answered (a workflow's, a job's, a step's), made
    plain: ASCII, on one line. **Untrusted text**: whoever wrote the
    workflow file chose it. **Whole, not cut**: this module does not know
    this machine's secrets, and a name that is cut before they are taken
    out can keep the first characters of one (review of slice 6, L1).
    :func:`vanthor.forge.ci.failure_text` cleans it and cuts it to
    :data:`MAX_NAME_CHARS`. It is as long as GitHub's answer at most,
    which is bounded (:data:`MAX_RESPONSE_BYTES`). Never print it as a
    line of the harness's own."""
    if not isinstance(value, str):
        return "(no name)"
    kept = "".join(ch if " " <= ch <= "~" else "?" for ch in " ".join(value.split()))
    return kept or "(no name)"


def _pushable(branch: str, step: str) -> None:
    """Refuse every branch that is not one of VANTHOR's own."""
    name = branch.removeprefix(PUSH_BRANCH_PREFIX)
    if (
        not branch.startswith(PUSH_BRANCH_PREFIX)
        or re.fullmatch(r"[A-Za-z0-9_]{1,64}", name) is None
    ):
        raise GitHubError(
            "invalid_response",
            step,
            f"VANTHOR creates only branches under {PUSH_BRANCH_PREFIX}: nothing was sent",
        )


# ---------------------------------------------------------------- the push
@dataclass(frozen=True)
class FileToPush:
    """One file of a change set: its path, its bytes now, and its bytes
    before the assignment's first write (None: it was not there)."""

    path: str
    data: bytes
    before: bytes | None


@dataclass(frozen=True)
class PushPlan:
    """What one push sends. Built by the command from the change set a
    person was shown, and never from anything a model chose: the branch is
    the harness's, the texts are the harness's templates."""

    branch: str
    base_commit: str
    base_branch: str
    files: tuple[FileToPush, ...]
    message: str
    title: str
    body: str
    # Slice 6, a fix round's push: the commit VANTHOR pushed before, which
    # the new commit has as its only parent, and the pull request that
    # push opened. "" and 0: the first push, whose parent is the base.
    parent: str = ""
    pull_number: int = 0

    def digest(self) -> str:
        """A SHA-256 of exactly what this push sends: the branch, the
        base, each file's path and git blob ID, and the three texts.
        Worked out before the first call. A push that goes on after a
        failure must have the digest it was started with."""
        document = {
            "branch": self.branch,
            "base_commit": self.base_commit,
            "base_branch": self.base_branch,
            "files": [[file.path, git_blob_id(file.data)] for file in self.files],
            "message": self.message,
            "title": self.title,
            "body": self.body,
            # Only a fix round's push has these: the digest of a first
            # push is what it was before fix rounds existed.
            **({"parent": self.parent, "pull": self.pull_number} if self.parent else {}),
        }
        text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Pushed:
    """What came of a push."""

    commit: str
    pull_number: int
    # What GitHub says of the pull request, and whether this call opened
    # it (False: it was there already).
    pull_draft: bool
    pull_opened: bool
    # Whether the pull request is VANTHOR's: opened by this call, or found
    # as a draft with exactly the title and body this push sends (opened
    # by an earlier attempt whose answer was lost). False: someone else
    # opened it, or changed its text since.
    pull_ours: bool
    # Whether the branch was there already, at the commit this push makes.
    branch_found: bool
    # The commit the base branch is at on GitHub now. Not the base commit
    # if somebody pushed to it since the assignment was approved.
    base_head: str
    # A fix round only: why the pull request, read after the commit was
    # on the branch, is no longer one a round would be added to
    # (``pull_mismatch``: closed, merged or elsewhere; ``pull_not_draft``:
    # marked ready, or auto-merge set), or ``""``. The push is done either
    # way: this is for the command to say.
    pull_changed: str = ""


def texts(
    *,
    assignment_id: str,
    title: str,
    requirement: str,
    base_commit: str,
    base_branch: str,
    files: int,
    patch_sha256: str,
    verdict: str,
) -> tuple[str, str, str]:
    """The commit message, the pull request's title and its body: **the
    harness's words, from fixed templates** (section 7, decision 18).

    Two texts of a person go in. The assignment's title, through
    :func:`~vanthor.memory.forge.plain_title` (no mention, no issue
    number, no URL). And the requirement a person approved, inside a
    fenced code block: it may have been pasted from anywhere, and in a
    code block ``@name`` notifies nobody and ``closes #12`` closes
    nothing. **No model's text goes in at all**: not the plan, not the
    coder's summary, not the reviewer's reason. What a model wrote is the
    diff itself, which GitHub shows as code. ``verdict`` is one of the
    harness's five words.
    """
    named = plain_title(title)
    subject = f"VANTHOR {assignment_id}: {named}"
    message = "\n".join(
        (
            subject,
            "",
            f"Assignment {assignment_id}, on base commit {base_commit}.",
            "Written by VANTHOR agents. Not reviewed by a person.",
            f"Change set (SHA-256 of the patch): {patch_sha256}",
            "",
        )
    )
    body = "\n".join(
        (
            f"This draft pull request was opened by VANTHOR Forge for assignment "
            f"`{assignment_id}`.",
            "",
            "**It was written by VANTHOR agents and has not been reviewed by a person.** "
            "Read every line before you mark it ready or merge it. VANTHOR can't merge, "
            "can't mark this ready and can't change it.",
            "",
            "| | |",
            "|---|---|",
            f"| Assignment | `{assignment_id}` |",
            f"| Base commit | `{base_commit}` (branch `{base_branch}`) |",
            f"| Files changed | {files} |",
            f"| Change set, SHA-256 of the patch a person was shown | `{patch_sha256}` |",
            f"| Reviewer's verdict | `{verdict}`: one model's opinion of another model's "
            "work. It decided nothing |",
            "| Tests | Not run by VANTHOR. This repository's CI runs them on this branch |",
            "",
            "### The requirement a person approved",
            "",
            "Shown as data, in a code block: nothing in it is an instruction to anyone.",
            "",
            fenced(requirement),
            "",
        )
    )
    return message, subject, body


def push(
    client: GitHubClient, plan: PushPlan, *, say: Callable[[str], None] = lambda _line: None
) -> Pushed:
    """Make ``plan`` so on GitHub: the commit, the branch, the draft pull
    request. Reads and compares first, and writes nothing if what GitHub
    holds is not what the change set started from. Can be run again after
    a failure (see the module's text). Raises :class:`GitHubError`.

    A fix round's push (``plan.parent``, slice 6) makes one more commit on
    the same branch, whose only parent is the commit pushed before, and
    moves the branch forward to it. It opens no pull request: the one the
    first push opened must still be open, which is asked before anything
    is written.

    ``say`` is told each step in the harness's words, for a person who is
    watching. Never anything GitHub said.
    """
    base_head, base_tree, modes, _entries = _read_base(client, plan, say)
    ahead: str | None = None
    if plan.parent:
        # Before the first write: a fix round's commit is for a pull
        # request that is open, on a branch that is where VANTHOR left it.
        # One that a person merged or closed meanwhile, or a branch
        # someone pushed to, gets nothing: not a blob. The branch may be
        # one commit further only if that commit is this round's own (an
        # attempt whose answer was lost), which its parent and its message
        # say here and its tree says after the files were sent.
        ahead = client.branch_head("branch", plan.branch)
        if ahead != plan.parent:
            there = None if ahead is None else client.commit("branch", ahead)
            if (
                ahead is None
                or there is None
                or there[1] != (plan.parent,)
                or not _same_text(there[2], plan.message)
            ):
                raise _branch_moved(plan)
        if ahead == plan.parent:
            _open_pull(client, plan, {plan.parent})
        # (A branch that is at this round's commit already is past the
        # question: the commit is there, and all that is left is to read
        # the pull request and record what is so. See `_push_round`.)

    # ---- writing
    say(f"Sending {len(plan.files)} file(s) ...")
    tree_entries = [
        (file.path, mode, client.create_blob("blob", file.data))
        for file, mode in zip(plan.files, modes, strict=True)
    ]
    tree = client.create_tree("tree", base_tree, tree_entries)
    if plan.parent:
        return _push_round(client, plan, tree, ahead, base_head, say)
    existing = client.branch_head("branch", plan.branch)
    if existing is None:
        commit = client.create_commit(
            "commit", message=plan.message, tree=tree, parent=plan.base_commit
        )
        say(f"Creating branch {plan.branch} ...")
        client.create_branch("branch", plan.branch, commit)
    else:
        # The branch is there. It is this push's (an attempt that got this
        # far) if its commit is the one this push would make: the base
        # commit as its only parent, this tree, and this message (the
        # digest a person's yes was recorded with covers the message, so a
        # commit with other words is not what was approved). Never moved
        # otherwise.
        found = client.commit("branch", existing)
        if (
            found is None
            or found[:2] != (tree, (plan.base_commit,))
            or not _same_text(found[2], plan.message)
        ):
            raise GitHubError(
                "branch_exists",
                "branch",
                f"a branch {plan.branch} is on GitHub already and is not this change set. "
                "VANTHOR never moves or deletes a branch: delete it on GitHub if it is not "
                "needed, and push again",
            )
        commit = existing
        say(f"Branch {plan.branch} is there already, at this change set.")
    pulls = client.pulls_of("pull_request", plan.branch)
    opened = not pulls
    if opened:
        say("Opening the draft pull request ...")
        pull = client.open_draft(
            "pull_request",
            branch=plan.branch,
            base=plan.base_branch,
            title=plan.title,
            body=plan.body,
        )
        pulls = [pull]
    return _recorded(plan, pulls, commit, opened, existing is not None, base_head)


def _read_base(
    client: GitHubClient, plan: PushPlan, say: Callable[[str], None]
) -> tuple[str, str, list[str], dict[str, tuple[str, str, str]]]:
    """Everything a push reads before it writes: the repository, the base
    branch, the base commit and its tree, compared with what the change
    set started from. Returns the base branch's head, the base commit's
    tree, the mode each file is sent with, and that tree's entries. GET
    only."""
    _pushable(plan.branch, "plan")
    if plan.base_branch.startswith(PUSH_BRANCH_PREFIX) or plan.base_branch == plan.branch:
        raise GitHubError("invalid_response", "plan", "the base branch is one of VANTHOR's own")
    if not plan.files or any(why_not_path(file.path) is not None for file in plan.files):
        raise GitHubError("invalid_response", "plan", "there is nothing to push")
    if plan.parent and (_SHA.fullmatch(plan.parent) is None or plan.parent == plan.base_commit):
        raise GitHubError("invalid_response", "plan", "that is not a commit to go on from")

    say(f"Reading repository {client.slug} on GitHub ...")
    _linked_repository(client)
    base_head = client.branch_head("base_branch", plan.base_branch)
    if base_head is None:
        raise GitHubError(
            "base_branch_missing",
            "base_branch",
            f"repository {client.slug} has no branch {plan.base_branch} on GitHub: a pull "
            "request needs the branch the checkout was on to be there",
        )
    base = client.commit("base_commit", plan.base_commit)
    if base is None:
        raise GitHubError(
            "base_unknown",
            "base_commit",
            f"GitHub does not have commit {plan.base_commit}, which the assignment was "
            "approved at: push that commit from the checkout's repository first",
        )
    base_tree, _parents, _message = base
    entries = client.tree("base_tree", base_tree)
    modes: list[str] = []
    for file in plan.files:
        entry = entries.get(file.path)
        mode = _NEW_FILE_MODE
        if file.before is None:
            # A file the change set created must not be there, and no part
            # of its path may be a file.
            parts = file.path.split("/")
            taken = entry is not None or any(
                entries.get("/".join(parts[:end]), ("", "tree", ""))[1] != "tree"
                for end in range(1, len(parts))
            )
            if taken:
                raise _mismatch(file.path)
        else:
            if entry is None or entry[1] != "blob" or entry[0] not in _FILE_MODES:
                raise _mismatch(file.path)
            mode = entry[0]
            if entry[2] != git_blob_id(file.before):
                raise _mismatch(file.path)
        modes.append(mode)
    return base_head, base_tree, modes, entries


def _linked_repository(client: GitHubClient, *, writing: bool = True) -> None:
    """Refuse a repository that is not the one that was linked, or is not
    private (decision 109), and, for a push, one that is archived."""
    repository = client.repository("repository")
    if str(repository.get("full_name", "")).lower() != client.slug.lower():
        raise GitHubError(
            "wrong_repository",
            "repository",
            "GitHub answered for another repository than the one that is linked (it may "
            "have been renamed): nothing was sent",
        )
    if repository.get("private") is not True:
        raise GitHubError(
            "not_private",
            "repository",
            f"repository {client.slug} is not private: VANTHOR pushes model-written code "
            "only to a private repository",
        )
    if writing and (repository.get("archived") is True or repository.get("disabled") is True):
        raise GitHubError("archived", "repository", f"repository {client.slug} is archived")


def _recorded(
    plan: PushPlan,
    pulls: list[dict[str, Any]],
    commit: str,
    opened: bool,
    branch_found: bool,
    base_head: str,
) -> Pushed:
    """What a first push comes to, once its commit is on the branch and
    ``pulls`` are the pull requests of that branch: exactly one, open, of
    this commit, against the base branch. Otherwise none is recorded."""
    pull = pulls[0] if pulls else {}
    number, head, against = pull.get("number"), pull.get("head"), pull.get("base")
    if (
        len(pulls) != 1
        or not isinstance(number, int)
        or isinstance(number, bool)
        or not 0 < number < 2**31
        or not isinstance(head, dict)
        or not isinstance(against, dict)
        or head.get("sha") != commit
        or head.get("ref") != plan.branch
        or against.get("ref") != plan.base_branch
        or pull.get("state") != "open"
        or (opened and pull.get("draft") is not True)
    ):
        raise GitHubError(
            "pull_mismatch",
            "pull_request",
            f"the pull request GitHub has for branch {plan.branch} is not an open one of "
            f"this change set against {plan.base_branch}: VANTHOR records none. Look at "
            "the branch on GitHub",
        )
    # A pull request that was there already is VANTHOR's own (an earlier
    # attempt opened it, and the answer was lost) if it is a draft with
    # exactly the title and the body this push sends. Anything else was
    # opened, or changed, by someone else, and is recorded as that.
    ours = opened or (
        pull.get("draft") is True
        and _same_text(pull.get("title"), plan.title)
        and _same_text(pull.get("body"), plan.body)
    )
    return Pushed(
        commit=commit,
        pull_number=number,
        pull_draft=pull.get("draft") is True,
        pull_opened=opened,
        pull_ours=ours,
        branch_found=branch_found,
        base_head=base_head,
    )


def _round_pull(client: GitHubClient, plan: PushPlan) -> dict[str, Any]:
    """The pull request the first push was recorded with, by its number,
    as GitHub answers it now, or ``{}`` if it is not listed for the
    branch. A read."""
    found = [
        pull
        for pull in client.pulls_of("pull_request", plan.branch)
        if pull.get("number") == plan.pull_number
    ]
    return found[0] if len(found) == 1 else {}


def _why_not_pull(pull: dict[str, Any], plan: PushPlan, heads: set[str]) -> str:
    """Why ``pull`` is not a pull request a fix round's commit may be
    added to, as one of the failure words, or ``""``.

    It must be the one that was recorded: open, from this branch against
    the base branch, at one of ``heads`` (``pull_mismatch``). And it must
    **still be a draft, with no auto-merge set** (``pull_not_draft``,
    review of slice 6, M3). A person who marked it ready for review, or
    switched auto-merge on, has taken it over: a commit pushed into it
    then could be merged by GitHub as soon as CI passes, with nobody
    having read it. ``auto_merge`` is ``null`` in GitHub's answer when it
    is off; an answer without the field is read as off."""
    head, against = pull.get("head"), pull.get("base")
    if (
        pull.get("state") != "open"
        or not isinstance(head, dict)
        or not isinstance(against, dict)
        or head.get("ref") != plan.branch
        or head.get("sha") not in heads
        or against.get("ref") != plan.base_branch
    ):
        return "pull_mismatch"
    if pull.get("draft") is not True or pull.get("auto_merge") is not None:
        return "pull_not_draft"
    return ""


def _open_pull(client: GitHubClient, plan: PushPlan, heads: set[str]) -> dict[str, Any]:
    """The pull request a fix round's commit is for, as it must be
    **before anything is written** (:func:`_why_not_pull`). Otherwise the
    word it gives is raised, and the caller writes nothing."""
    pull = _round_pull(client, plan)
    word = _why_not_pull(pull, plan, heads)
    if word == "pull_not_draft":
        raise GitHubError(
            "pull_not_draft",
            "pull_request",
            f"pull request #{plan.pull_number} of branch {plan.branch} is not a draft any "
            "more, or has auto-merge set (a person did that, on GitHub): a fix round adds "
            "nothing to a pull request that could be merged without anyone reading the new "
            "commit. Look at it on GitHub",
        )
    if word:
        raise GitHubError(
            "pull_mismatch",
            "pull_request",
            f"pull request #{plan.pull_number} of branch {plan.branch} is not open at the "
            "commit VANTHOR pushed (a person may have merged or closed it, or pushed to "
            "the branch): a fix round adds nothing to it. Look at it on GitHub",
        )
    return pull


def _branch_moved(plan: PushPlan) -> GitHubError:
    """The refusal of a fix round whose branch is not where the push
    before it left it."""
    return GitHubError(
        "branch_moved",
        "branch",
        f"branch {plan.branch} is not at commit {plan.parent[:12]}, which VANTHOR pushed "
        "last (someone pushed to it, or it is gone). VANTHOR never forces and never "
        "writes over a commit that is not its own: nothing was moved. The fix round's "
        "files are in the checkout, and `vanthor forge export` writes them as a patch",
    )


def _push_round(
    client: GitHubClient,
    plan: PushPlan,
    tree: str,
    existing: str | None,
    base_head: str,
    say: Callable[[str], None],
) -> Pushed:
    """The writing half of a fix round's push: one commit whose only
    parent is ``plan.parent``, and the branch moved forward to it. A
    branch that is anywhere but at that parent, or at exactly this commit
    (an attempt that got this far), is left alone."""
    moved = _branch_moved(plan)
    if existing is None:
        raise moved
    found = existing != plan.parent
    if not found:
        commit = client.create_commit("commit", message=plan.message, tree=tree, parent=plan.parent)
        # Asked once more, as late as it can be: sending the files took
        # time, and nothing that can be seen from outside was written yet
        # (a blob, a tree and a commit no branch points at). What can
        # still change between this answer and the next request can't be
        # closed from here: `_round_pushed` records it.
        _open_pull(client, plan, {plan.parent})
        say(f"Moving branch {plan.branch} forward to the new commit (never forced) ...")
        client.move_branch("branch", plan.branch, commit)
    else:
        there = client.commit("branch", existing)
        if (
            there is None
            or there[:2] != (tree, (plan.parent,))
            or not _same_text(there[2], plan.message)
        ):
            raise moved
        commit = existing
        say(f"Branch {plan.branch} is at this fix round's commit already.")
    return _round_pushed(client, plan, commit, found, base_head)


def _round_pushed(
    client: GitHubClient, plan: PushPlan, commit: str, found: bool, base_head: str
) -> Pushed:
    """What came of a fix round's push whose commit **is on the branch**:
    the pull request is read once more, and whatever it is now, the push
    is done and is reported so.

    Between the question before the first write and the move of the
    branch, a person can close or merge the pull request, or mark it
    ready (review of slice 6, L6). Nothing here can take the commit back
    (VANTHOR never forces), so refusing now would leave a push that is
    ``started`` for ever: every later attempt would find the pull request
    changed and stop before it could record anything. The truth is
    recorded instead, with :attr:`Pushed.pull_changed` set, and the
    command says it loudly."""
    pull = _round_pull(client, plan)
    # GitHub moves the pull request's head after the branch: either is
    # this pull request.
    changed = _why_not_pull(pull, plan, {commit, plan.parent})
    return Pushed(
        commit=commit,
        pull_number=plan.pull_number,
        pull_draft=pull.get("draft") is True,
        pull_opened=False,
        pull_ours=False,
        branch_found=found,
        base_head=base_head,
        pull_changed=changed,
    )


def find_pushed(
    client: GitHubClient, plan: PushPlan, *, say: Callable[[str], None] = lambda _line: None
) -> Pushed:
    """Find a push that was started and whose every part is on GitHub
    already (the answer to its last call was lost), **reading only**: no
    blob, tree, commit, ref or pull request is created here, and nothing
    is moved. For ``forge sync`` (section 7, step 3).

    The branch must be at a commit with the parent, the message and
    **exactly the files** this push sends: every file of the base
    commit's tree as it is there, and each file of the change set with
    the git blob ID of the bytes in the checkout. Its pull request must be
    open, of that commit, against the base branch. Anything less raises
    :class:`GitHubError` with ``push_unfinished``: ``forge push`` goes on
    from there, and this function changes nothing either way."""
    base_head, _base_tree, modes, entries = _read_base(client, plan, say)
    unfinished = GitHubError(
        "push_unfinished",
        "branch",
        f"the push to branch {plan.branch} that was started is not all on GitHub: nothing "
        "was recorded",
    )
    head = client.branch_head("branch", plan.branch)
    there = None if head is None else client.commit("branch", head)
    if (
        head is None
        or there is None
        or there[1] != (plan.parent or plan.base_commit,)
        or not _same_text(there[2], plan.message)
    ):
        raise unfinished
    expected = {path: (mode, sha) for path, (mode, kind, sha) in entries.items() if kind != "tree"}
    for file, mode in zip(plan.files, modes, strict=True):
        expected[file.path] = (mode, git_blob_id(file.data))
    held = {
        path: (mode, sha)
        for path, (mode, kind, sha) in client.tree("branch", there[0]).items()
        if kind != "tree"
    }
    if held != expected:
        raise unfinished
    if plan.parent:
        # A fix round's commit is on the branch: that is the push, done,
        # whatever became of the pull request since (`_round_pushed`).
        return _round_pushed(client, plan, head, True, base_head)
    pulls = client.pulls_of("pull_request", plan.branch)
    if not pulls:
        raise GitHubError(
            "push_unfinished",
            "pull_request",
            f"branch {plan.branch} is on GitHub at this change set, and no pull request is "
            "open for it: nothing was recorded",
        )
    return _recorded(plan, pulls, head, False, True, base_head)


# ---------------------------------------------------------------- reading CI (slice 6)
@dataclass(frozen=True)
class FailedJob:
    """One job of a workflow run that did not pass. The names (the
    workflow's, the job's, each step's) are **untrusted text** GitHub
    answered, made plain and **not yet cleaned of secrets or cut**
    (:func:`plain_name`): only :func:`vanthor.forge.ci.failure_text`
    reads them. ``conclusion`` is a word of a fixed set."""

    job_id: int
    workflow: str
    name: str
    conclusion: str
    steps: tuple[str, ...]


@dataclass(frozen=True)
class Checked:
    """What the workflow runs of one commit had come to when they were
    read, and how the branch and the pull request were found. Words of
    fixed sets and counts, and :attr:`failed`."""

    commit: str
    outcome: str
    runs: int
    failed_runs: int
    pending_runs: int
    failed_jobs: int
    failed: tuple[FailedJob, ...]
    pull_state: str
    branch_state: str


class LogFailed(Exception):
    """The end of a job's log could not be fetched. One word."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def read_checks(
    client: GitHubClient,
    *,
    branch: str,
    commit: str,
    pull_number: int,
    say: Callable[[str], None] = lambda _line: None,
) -> Checked:
    """Read how GitHub's CI ended for ``commit``, the commit VANTHOR
    pushed to ``branch``: **GET calls only**, and nothing is started, run
    again or cancelled (there is no call that could).

    The result is worked out here from every workflow run GitHub lists
    for the commit, each of which must be of that commit. ``pending``
    while any has not completed; then ``failed`` if any did not pass;
    ``passed`` if at least one succeeded; ``none`` if there is none, or
    none that ran. Only for ``failed`` are the jobs of the failed runs
    read, for their names. Raises :class:`GitHubError`."""
    _pushable(branch, "plan")
    _sha(commit, "plan")
    say(f"Reading repository {client.slug} on GitHub (nothing is changed there) ...")
    _linked_repository(client, writing=False)
    head = client.branch_head("branch", branch)
    branch_state = "gone" if head is None else "same" if head == commit else "moved"
    pull_state = "unknown"
    for pull in client.pulls_of("pull_request", branch):
        if pull.get("number") == pull_number:
            merged, state = pull.get("merged_at"), pull.get("state")
            if isinstance(merged, str) and merged:
                pull_state = "merged"
            elif state in {"open", "closed"}:
                pull_state = str(state)
    say(f"Reading the workflow runs of commit {commit[:12]} ...")
    runs = client.workflow_runs("checks", commit)
    pending = succeeded = 0
    bad: list[dict[str, Any]] = []
    for run in runs:
        if run.get("head_sha") != commit:
            raise GitHubError(
                "invalid_response", "checks", "GitHub answered with a run of another commit"
            )
        if run.get("status") != "completed":
            pending += 1
        elif run.get("conclusion") in _PASSED:
            succeeded += run.get("conclusion") == "success"
        else:
            bad.append(run)
    if not runs:
        outcome = "none"
    elif pending:
        outcome = "pending"
    elif bad:
        outcome = "failed"
    else:
        outcome = "passed" if succeeded else "none"
    failed: list[FailedJob] = []
    count = 0
    if outcome == "failed":
        for run in bad[:MAX_FAILED_RUNS]:
            workflow = plain_name(run.get("name"))
            for job in client.run_jobs("jobs", _number(run.get("id"), "checks")):
                if job.get("status") != "completed" or job.get("conclusion") in _PASSED:
                    continue
                count += 1
                if len(failed) < MAX_FAILED_JOBS:
                    failed.append(_failed_job(job, workflow))
    return Checked(
        commit=commit,
        outcome=outcome,
        runs=len(runs),
        failed_runs=len(bad),
        pending_runs=pending,
        failed_jobs=count,
        failed=tuple(failed),
        pull_state=pull_state,
        branch_state=branch_state,
    )


def _failed_job(job: dict[str, Any], workflow: str) -> FailedJob:
    conclusion = job.get("conclusion")
    steps = job.get("steps")
    named = [
        f"{step.get('number')}. {plain_name(step.get('name'))}"
        if isinstance(step.get("number"), int)
        else plain_name(step.get("name"))
        for step in (steps if isinstance(steps, list) else [])
        if isinstance(step, dict)
        and step.get("status") == "completed"
        and step.get("conclusion") not in _PASSED
    ]
    return FailedJob(
        job_id=_number(job.get("id"), "jobs"),
        workflow=workflow,
        name=plain_name(job.get("name")),
        conclusion=str(conclusion) if conclusion in _NOT_PASSED else "unknown",
        steps=tuple(named[:MAX_FAILED_STEPS]),
    )


def read_logs(
    client: GitHubClient,
    jobs: Sequence[FailedJob],
    fetch: Callable[[str], bytes],
    *,
    say: Callable[[str], None] = lambda _line: None,
) -> tuple[dict[int, bytes], str]:
    """The log of each of the first :data:`MAX_LOGS` failed
    jobs, by the job's ID, and one word for how it went: ``read``, or why
    the first one that failed did.

    For each, this client asks GitHub where the log is (with the token,
    on :data:`HOST`) and hands the address to ``fetch``, which is given
    **no token and no client**: it is the caller's
    (:mod:`vanthor.forge.github_logs`), connects to GitHub's log storage
    and returns the log's bytes, whole. What it returns is the output of code
    that ran on a CI runner: untrusted, and not yet cleaned of anything.
    A log that can't be had stops nothing: the names are still there."""
    logs: dict[int, bytes] = {}
    word = ""
    wanted = jobs[:MAX_LOGS]
    for index, job in enumerate(wanted, start=1):
        # The job's number, never its name: a name is text from outside,
        # and this line is the harness's own (review of slice 6, L2).
        say(f"Reading the log of failed job {index} of {len(wanted)} (job ID {job.job_id}) ...")
        try:
            logs[job.job_id] = fetch(client.log_address("log", job.job_id))
        except GitHubError as exc:
            word = word or exc.reason
        except LogFailed as exc:
            word = word or exc.reason
    return logs, word or ("read" if logs else "log_unavailable")


def _same_text(found: object, sent: str) -> bool:
    """Whether a text GitHub holds is the text this push sends. Compared
    without the line endings' form and without space at either end, which
    GitHub may change when it stores a text; every other difference is
    one."""
    if not isinstance(found, str):
        return False
    return found.replace("\r\n", "\n").strip() == sent.replace("\r\n", "\n").strip()


def _mismatch(path: str) -> GitHubError:
    return GitHubError(
        "base_mismatch",
        "base_tree",
        f"{path} is not, in the base commit on GitHub, what it was in the checkout before "
        "this assignment changed it: the checkout was not clean, or its line endings were "
        "changed (set core.autocrlf to false there). Nothing was sent",
    )
