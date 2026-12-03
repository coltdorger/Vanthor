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
  :meth:`GitHubClient._call`, which refuses a method and path that is not
  on the list. There is **no merge, no delete, no force, no update of a
  ref, no ready-for-review, no comment, no review, no label, no reviewer,
  no release and no setting** on it, and so no code here can do any of
  them. ``tests/security/test_forge_push_gate.py`` holds the list: adding
  a call fails it until the list, the test and the ADR agree.
* **Only refs under** ``refs/heads/vanthor/``. The one call that creates a
  ref is handed a branch this module checks itself, whatever its caller
  checked. Never the base branch, and a ref that exists is never moved.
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
# pull request. ADR-0022 section 7 lists more (a ref moved forward, check
# runs, a job's log): each is added by the slice that needs it, here and
# in the test that holds this list.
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
        that is not a 2xx raises :class:`GitHubError`.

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
        status = reply.status
        if len(reply.body) > MAX_RESPONSE_BYTES:
            raise GitHubError("too_large", step, "GitHub's answer was too large to read")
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
        said = self._said(reply.body)
        if 300 <= status <= 399:
            # Never followed: the next request would carry the token to
            # wherever the answer points.
            raise GitHubError(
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
        raise GitHubError(reason, step, words, status=status, said=said)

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
        return " ".join(self._clean(message).split())[:MAX_SAID_CHARS]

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

    ``say`` is told each step in the harness's words, for a person who is
    watching. Never anything GitHub said.
    """
    _pushable(plan.branch, "plan")
    if plan.base_branch.startswith(PUSH_BRANCH_PREFIX) or plan.base_branch == plan.branch:
        raise GitHubError("invalid_response", "plan", "the base branch is one of VANTHOR's own")
    if not plan.files or any(why_not_path(file.path) is not None for file in plan.files):
        raise GitHubError("invalid_response", "plan", "there is nothing to push")

    # ---- reading: nothing is written until all of this holds
    say(f"Reading repository {client.slug} on GitHub ...")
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
    if repository.get("archived") is True or repository.get("disabled") is True:
        raise GitHubError("archived", "repository", f"repository {client.slug} is archived")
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
    to_send: list[tuple[str, str]] = []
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
        to_send.append((file.path, mode))

    # ---- writing
    say(f"Sending {len(plan.files)} file(s) ...")
    tree_entries = [
        (file.path, mode, client.create_blob("blob", file.data))
        for file, (_path, mode) in zip(plan.files, to_send, strict=True)
    ]
    tree = client.create_tree("tree", base_tree, tree_entries)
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
    else:
        pull = pulls[0]
    number, head, against = pull.get("number"), pull.get("head"), pull.get("base")
    if (
        len(pulls) > 1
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
        branch_found=existing is not None,
        base_head=base_head,
    )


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
