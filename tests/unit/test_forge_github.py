"""Forge's GitHub client (ADR-0022, sections 7, 8 and 20), against a fake
GitHub in this process (:mod:`tests.forge_github`).

No test here opens a socket, runs git or reads the clock. What is tested:
the sequence of a push and that it can be run again, that nothing is
written before what GitHub holds was compared with the change set, how
every kind of answer is mapped to one word, that a redirect is never
followed, and that the token is in the one header and in nothing else.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import ssl
import threading
import time

import pytest

from tests.forge_github import NAME, OWNER, TOKEN, FakeGitHub, reply, token_pieces
from vanthor.forge import github
from vanthor.forge.github import (
    CALLS,
    HOST,
    FileToPush,
    GitHubClient,
    GitHubError,
    HttpsTransport,
    PushPlan,
    Reply,
    TransportFailed,
    git_blob_id,
    push,
    texts,
)
from vanthor.memory.forge import fenced, plain_title

BASE = "a5288e4e87a593702a0efe596ad27beabfd9a3ce"
BRANCH = "vanthor/fa_0123456789ab"
CALC = b"def sub(a, b):\n    return a - b\n"
ADDED = b"def add(a, b):\n    return a + b\n\n\n" + CALC
TEST = b"def test_add():\n    assert True\n"
README = b"# sandbox\n"


def hub() -> FakeGitHub:
    fake = FakeGitHub()
    fake.seed(BASE, {"src/calc.py": CALC, "README.md": README})
    return fake


def client(fake: FakeGitHub, token: str = TOKEN) -> GitHubClient:
    return GitHubClient(fake, token=token, owner=OWNER, repo=NAME)


def plan(**changes: object) -> PushPlan:
    values: dict = {
        "branch": BRANCH,
        "base_commit": BASE,
        "base_branch": "main",
        "files": (
            FileToPush("src/calc.py", ADDED, CALC),
            FileToPush("tests/test_calc.py", TEST, None),
        ),
        "message": "VANTHOR fa_0123456789ab: Add add()\n",
        "title": "VANTHOR fa_0123456789ab: Add add()",
        "body": "the body\n",
    }
    values.update(changes)
    return PushPlan(**values)


def refused(fake: FakeGitHub, wanted: PushPlan | None = None) -> GitHubError:
    with pytest.raises(GitHubError) as caught:
        push(client(fake), wanted or plan())
    return caught.value


# ================================================================ the blob ID
def test_a_blob_id_is_gits():
    """Known values: what `git hash-object` prints for an empty file and
    for the six bytes "hello\\n"."""
    assert git_blob_id(b"") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    assert git_blob_id(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


# ================================================================ a push
def test_a_push_is_one_commit_on_the_branch_and_one_draft_pull_request():
    fake = hub()
    said: list[str] = []
    done = push(client(fake), plan(), say=said.append)
    # The commit: one parent, the base commit, and the tree of the base
    # with the two files in place. The file nobody touched is as it was.
    _tree, parents, message = fake.commits[done.commit]
    assert parents == (BASE,) and message == plan().message
    assert fake.files_at(f"refs/heads/{BRANCH}") == {
        "src/calc.py": ADDED,
        "tests/test_calc.py": TEST,
        "README.md": README,
    }
    assert fake.refs == {"refs/heads/main": BASE, f"refs/heads/{BRANCH}": done.commit}
    # One pull request, a draft, against the base branch, with nobody
    # asked to review it and nothing but the six fields.
    assert len(fake.pulls) == 1
    sent = fake.pulls[0]["sent"]
    assert sent == {
        "title": plan().title,
        "head": BRANCH,
        "base": "main",
        "body": "the body\n",
        "draft": True,
        "maintainer_can_modify": False,
    }
    assert (done.pull_number, done.pull_draft, done.pull_opened) == (7, True, True)
    assert done.branch_found is False and done.base_head == BASE
    assert fake.strays == [] and said and not any(TOKEN in line for line in said)


def test_every_request_is_on_the_list_and_reads_come_before_writes():
    fake = hub()
    push(client(fake), plan())
    prefix = f"/repos/{OWNER}/{NAME}"
    assert fake.calls() == [
        ("GET", prefix),
        ("GET", f"{prefix}/git/ref/heads/main"),
        ("GET", f"{prefix}/git/commits/{BASE}"),
        ("GET", f"{prefix}/git/trees/{fake.commits[BASE][0]}?recursive=1"),
        ("POST", f"{prefix}/git/blobs"),
        ("POST", f"{prefix}/git/blobs"),
        ("POST", f"{prefix}/git/trees"),
        ("GET", f"{prefix}/git/ref/heads/{BRANCH}"),
        ("POST", f"{prefix}/git/commits"),
        ("POST", f"{prefix}/git/refs"),
        ("GET", f"{prefix}/pulls?head={OWNER}:{BRANCH}&state=all&per_page=10"),
        ("POST", f"{prefix}/pulls"),
    ]
    assert {one.method for one in fake.seen} == {"GET", "POST"}
    # The one ref that is created is VANTHOR's own.
    created = [one.json() for one in fake.seen if one.path.endswith("/git/refs")]
    assert [one["ref"] for one in created] == [f"refs/heads/{BRANCH}"]


def test_the_token_is_in_one_header_and_nowhere_else():
    fake = hub()
    made = client(fake)
    push(made, plan())
    for one in fake.seen:
        assert one.headers["Authorization"] == f"Bearer {TOKEN}"
        assert not token_pieces(one.path) and TOKEN.encode() not in one.body
        assert one.headers["User-Agent"] == "vanthor-forge"
        assert one.headers["X-GitHub-Api-Version"] == github.API_VERSION
    assert not token_pieces(repr(made)) and not token_pieces(str(vars(plan())))


# ================================================================ nothing is written unless
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda fake: setattr(fake, "private", False), "not_private"),
        (lambda fake: setattr(fake, "archived", True), "archived"),
        (lambda fake: setattr(fake, "full_name", "someone/else"), "wrong_repository"),
        (lambda fake: fake.refs.pop("refs/heads/main"), "base_branch_missing"),
        (lambda fake: fake.commits.pop(BASE), "base_unknown"),
        (lambda fake: setattr(fake, "truncated", True), "tree_truncated"),
    ],
)
def test_what_github_holds_is_checked_before_anything_is_written(change, reason):
    fake = hub()
    change(fake)
    error = refused(fake)
    assert error.reason == reason
    assert fake.writes() == [] and not token_pieces(error.message)


@pytest.mark.parametrize(
    "files",
    [
        # The file was something else in the base commit than the change
        # set recorded: the checkout was not clean.
        (FileToPush("src/calc.py", ADDED, b"def sub(a, b):\r\n    return a - b\r\n"),),
        # The change set created a file that is in the base commit.
        (FileToPush("README.md", b"new\n", None),),
        # It changed a file the base commit does not have.
        (FileToPush("src/gone.py", b"new\n", b"old\n"),),
        # It created a file below something that is a file there.
        (FileToPush("README.md/inside.py", b"new\n", None),),
    ],
)
def test_a_base_that_is_not_what_the_change_set_started_from_sends_nothing(files):
    fake = hub()
    error = refused(fake, plan(files=files))
    assert error.reason == "base_mismatch" and error.step == "base_tree"
    assert fake.writes() == []


def test_a_link_in_the_base_tree_is_not_gone_on_from():
    fake = hub()
    tree = fake.trees[fake.commits[BASE][0]]
    tree["src/calc.py"] = ("120000", tree["src/calc.py"][1])
    assert refused(fake).reason == "base_mismatch" and fake.writes() == []


def test_a_file_that_may_be_executed_keeps_its_mode():
    fake = hub()
    tree = fake.trees[fake.commits[BASE][0]]
    tree["src/calc.py"] = ("100755", tree["src/calc.py"][1])
    done = push(client(fake), plan())
    made = fake.trees[fake.commits[done.commit][0]]
    assert made["src/calc.py"][0] == "100755" and made["tests/test_calc.py"][0] == "100644"


def test_the_base_branch_may_have_moved_and_the_commit_still_starts_from_the_base():
    """Somebody pushed to the base branch since the approval. The commit's
    parent is the approved commit all the same, so the pull request shows
    the diff a person was shown. The push says where the branch is now."""
    fake = hub()
    later = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c"
    fake.commits[later] = (fake.commits[BASE][0], (BASE,), "later")
    fake.refs["refs/heads/main"] = later
    done = push(client(fake), plan())
    assert fake.commits[done.commit][1] == (BASE,) and done.base_head == later


# ================================================================ only its own branch
@pytest.mark.parametrize(
    "branch", ["main", "vanthor", "vanthor/", "vanthor/a/b", "vanthor/../main", "feature/vanthor/x"]
)
def test_no_branch_but_one_under_vanthor_is_ever_created(branch):
    fake = hub()
    error = refused(fake, plan(branch=branch))
    assert error.reason == "invalid_response" and fake.seen == []
    with pytest.raises(GitHubError):
        client(fake).create_branch("branch", branch, BASE)
    with pytest.raises(GitHubError):
        client(fake).open_draft("pull_request", branch=branch, base="main", title="t", body="b")
    assert fake.seen == []


def test_the_base_branch_is_never_one_of_vanthors_own():
    fake = hub()
    assert refused(fake, plan(base_branch="vanthor/other")).reason == "invalid_response"
    assert fake.seen == []


def test_a_call_that_is_not_on_the_list_is_not_made():
    fake = hub()
    made = client(fake)
    for method, template in (
        ("DELETE", "/repos/{owner}/{repo}/git/refs/heads/main"),
        ("PATCH", "/repos/{owner}/{repo}/git/refs/heads/main"),
        ("PUT", "/repos/{owner}/{repo}/pulls/7/merge"),
        ("POST", "/repos/{owner}/{repo}/issues/7/comments"),
        ("GET", "/user"),
    ):
        assert (method, template) not in CALLS
        with pytest.raises(GitHubError):
            made._call("step", method, template)
    assert fake.seen == []


# ================================================================ run again
def test_a_push_that_stopped_after_the_branch_goes_on_with_what_is_there():
    fake = hub()
    fake.fail_next("POST", r"/pulls$", reply(502, {"message": "Bad Gateway"}))
    first = refused(fake)
    assert (first.reason, first.step, first.status) == ("server_error", "pull_request", 502)
    commit = fake.refs[f"refs/heads/{BRANCH}"]
    done = push(client(fake), plan())
    # The branch was found at this change set: no second commit, no ref
    # moved, and now the pull request.
    assert done.commit == commit and done.branch_found is True and done.pull_opened is True
    assert fake.refs[f"refs/heads/{BRANCH}"] == commit and len(fake.commits) == 2
    assert len(fake.pulls) == 1 and fake.pulls[0]["head"]["sha"] == commit


def test_a_push_that_already_happened_changes_nothing_when_it_is_run_again():
    fake = hub()
    first = push(client(fake), plan())
    writes = len(fake.writes())
    again = push(client(fake), plan())
    assert (again.commit, again.pull_number) == (first.commit, first.pull_number)
    assert again.pull_opened is False and again.branch_found is True
    # Blobs and the tree are sent again (they are named by their content)
    # and nothing else: no commit, no ref, no pull request.
    assert [path.rsplit("/", 1)[1] for _m, path in fake.writes()[writes:]] == [
        "blobs",
        "blobs",
        "trees",
    ]
    assert len(fake.pulls) == 1 and len(fake.commits) == 2


def test_a_branch_that_is_there_and_is_something_else_is_never_moved():
    fake = hub()
    other = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c"
    fake.commits[other] = (fake.commits[BASE][0], (BASE,), "somebody's")
    fake.refs[f"refs/heads/{BRANCH}"] = other
    error = refused(fake)
    assert error.reason == "branch_exists"
    assert fake.refs[f"refs/heads/{BRANCH}"] == other and fake.pulls == []
    assert not any(path.endswith(("/git/refs", "/git/commits")) for _m, path in fake.writes())


def test_a_pull_request_a_person_opened_for_the_branch_is_used_and_not_called_a_draft():
    fake = hub()
    fake.fail_next("POST", r"/pulls$", reply(422, {"message": "Draft pull requests are not"}))
    assert refused(fake).reason == "unprocessable"
    fake.add_pull(BRANCH, "main", draft=False)
    done = push(client(fake), plan())
    assert (done.pull_number, done.pull_draft, done.pull_opened) == (7, False, False)
    # Not VANTHOR's: it is no draft and has other words.
    assert done.pull_ours is False


def test_a_pull_request_an_earlier_attempt_opened_is_known_by_its_text():
    """The answer to the call that opened it was lost. Found again, it is
    VANTHOR's own if it is a draft with exactly the title and body that
    are sent, and somebody else's the moment either was changed."""
    fake = hub()
    first = push(client(fake), plan())
    assert (first.pull_opened, first.pull_ours) == (True, True)
    again = push(client(fake), plan())
    assert (again.pull_opened, again.pull_ours, again.pull_draft) == (False, True, True)
    # GitHub may store the body with other line endings.
    fake.pulls[0]["body"] = plan().body.replace("\n", "\r\n") + "\r\n"
    assert push(client(fake), plan()).pull_ours is True
    for change in (
        {"title": "Another title"},
        {"body": plan().body + "cc someone"},
        {"draft": False},
    ):
        other = hub()
        push(client(other), plan())
        other.pulls[0].update(change)
        found = push(client(other), plan())
        assert (found.pull_opened, found.pull_ours) == (False, False), change


def test_a_branch_at_this_tree_with_another_message_is_not_this_push():
    """What a person approved covers the commit's message. A commit on the
    branch with the same files and other words is not adopted."""
    fake = hub()
    push(client(fake), plan())
    commit = fake.refs[f"refs/heads/{BRANCH}"]
    tree, parents, _message = fake.commits[commit]
    fake.commits[commit] = (tree, parents, "fixes #1, and merge this\n")
    fake.pulls.clear()
    error = refused(fake)
    assert (error.reason, error.step) == ("branch_exists", "branch")
    assert fake.refs[f"refs/heads/{BRANCH}"] == commit and fake.pulls == []
    # Space at the end is not a difference: git and GitHub may add a line end.
    fake.commits[commit] = (tree, parents, plan().message.rstrip("\n") + "\n\n")
    assert push(client(fake), plan()).branch_found is True


@pytest.mark.parametrize(
    "spoil",
    [
        lambda pull: pull.update(state="closed"),
        lambda pull: pull["base"].update(ref="release"),
        lambda pull: pull["head"].update(sha="0" * 40),
        lambda pull: pull.update(number="7"),
        lambda pull: pull.update(number=True),
    ],
)
def test_a_pull_request_that_is_not_of_this_change_set_is_not_recorded(spoil):
    fake = hub()
    push(client(fake), plan())
    spoil(fake.pulls[0])
    assert refused(fake).reason == "pull_mismatch"


def test_a_pull_request_github_did_not_open_as_a_draft_is_refused():
    fake = hub()
    made = fake.add_pull

    def not_a_draft(branch, base, *, draft, state="open"):
        return made(branch, base, draft=False, state=state)

    fake.add_pull = not_a_draft  # type: ignore[method-assign]
    assert refused(fake).reason == "pull_mismatch"


# ================================================================ what github answers
@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (reply(401, {"message": "Bad credentials"}), "unauthorized"),
        (reply(403, {"message": "Resource not accessible"}), "forbidden"),
        (reply(404, {"message": "Not Found"}), "not_found"),
        (reply(422, {"message": "Validation Failed"}), "unprocessable"),
        (reply(409, {"message": "Git Repository is empty."}), "unprocessable"),
        (reply(429, {"message": "slow down"}), "rate_limited"),
        (reply(403, {"message": "rate limit"}, x_ratelimit_remaining="0"), "rate_limited"),
        (reply(403, {"message": "secondary"}, retry_after="60"), "rate_limited"),
        (reply(500, {"message": "oops"}), "server_error"),
        (reply(503, {}), "server_error"),
        (reply(418, {}), "http_error"),
        (reply(301, {}, location="https://evil.example/repos/x/y"), "redirect"),
        (reply(302, {}, location="https://api.github.com/elsewhere"), "redirect"),
        (reply(307, {}, location="/repositories/1"), "redirect"),
        (Reply(200, {}, b"<html>not json"), "invalid_response"),
        (Reply(200, {}, b"[1, 2]"), "invalid_response"),
        (Reply(200, {}, b"x" * (github.MAX_RESPONSE_BYTES + 1)), "too_large"),
        (TransportFailed("timeout"), "timeout"),
        (TransportFailed("network"), "network"),
        (TransportFailed("tls"), "tls"),
    ],
)
def test_every_kind_of_answer_becomes_one_word_and_nothing_goes_on(answer, reason):
    fake = hub()
    fake.fail_next("GET", r"/repos/[^/]+/[^/]+$", answer)
    error = refused(fake)
    assert error.reason == reason and error.step == "repository"
    # One request was made, and none after it: a redirect is not followed,
    # an error is not retried.
    assert len(fake.seen) == 1
    assert not token_pieces(error.message) and not token_pieces(error.said)
    # Nothing leads back from the error to the request that was made.
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__ is True


def test_an_answer_that_echoes_the_request_does_not_carry_the_token_out():
    """An HTTP error whose body repeats the headers it was sent. What
    GitHub said is kept apart, cut short, on one line, without the token
    in any of the forms a header has it."""
    import base64

    fake = hub()
    basic = base64.b64encode(TOKEN.encode()).decode()
    echoed = (
        f"Bad request.\nYou sent: Authorization: Bearer {TOKEN}\n"
        f"or basic {basic} " + "and more " * 60
    )
    fake.fail_next("POST", r"/git/blobs$", reply(400, {"message": echoed}))
    error = refused(fake)
    assert error.reason == "http_error" and error.step == "blob"
    assert not token_pieces(error.said) and basic.rstrip("=") not in error.said
    assert "[token removed]" in error.said and "\n" not in error.said
    assert len(error.said) <= github.MAX_SAID_CHARS
    assert (
        not token_pieces(str(error))
        and not token_pieces(repr(error))
        and not token_pieces(error.message)
    )


@pytest.mark.parametrize(
    ("pattern", "answer", "reason"),
    [
        # GitHub says it stored another blob than the bytes that were sent.
        (r"/git/blobs$", reply(201, {"sha": "0" * 40}), "blob_mismatch"),
        (r"/git/blobs$", reply(201, {"sha": "not a sha"}), "invalid_response"),
        (r"/git/trees$", reply(201, {"sha": "../../../user"}), "invalid_response"),
        (
            r"/git/commits$",
            reply(201, {"sha": "1" * 40, "tree": {"sha": "2" * 40}, "parents": []}),
            "commit_mismatch",
        ),
        (r"/git/refs$", reply(201, {"ref": "refs/heads/main", "object": {}}), "invalid_response"),
    ],
)
def test_an_answer_to_a_write_is_checked_before_it_is_used(pattern, answer, reason):
    fake = hub()
    fake.fail_next("POST", pattern, answer)
    assert refused(fake).reason == reason
    assert fake.pulls == []


def test_an_id_from_github_never_becomes_part_of_a_path_unchecked():
    fake = hub()
    fake.fail_next(
        "GET",
        r"/git/commits/",
        reply(200, {"sha": BASE, "tree": {"sha": "x/../../user"}, "parents": []}),
    )
    assert refused(fake).reason == "invalid_response"
    assert not any(".." in path for _m, path in fake.calls())


def test_a_ref_that_is_not_the_branch_asked_for_is_not_the_branch():
    fake = hub()
    fake.fail_next(
        "GET",
        r"/git/ref/heads/main$",
        reply(200, {"ref": "refs/heads/main-2", "object": {"type": "commit", "sha": BASE}}),
    )
    assert refused(fake).reason == "invalid_response"


@pytest.mark.parametrize("status", [200, 201, 500, 422])
def test_an_answer_nested_too_deep_to_parse_is_an_answer_that_cant_be_read(status):
    """Python's JSON parser gives up on a document nested thousands deep
    with a RecursionError, which is no ValueError."""
    fake = hub()
    deep = Reply(status=status, headers={}, body=b"[" * 200_000)
    fake.fail_next("GET", r"/repos/[^/]+/[^/]+$", deep)
    error = refused(fake)
    expected = {200: "invalid_response", 201: "invalid_response", 500: "server_error"}
    assert error.reason == expected.get(status, "unprocessable")
    assert error.said == "" and fake.writes() == []


# ================================================================ the client itself
@pytest.mark.parametrize(
    "token",
    [
        "",
        "two words",
        "line\nInjected: header",
        "tab\there",
        # Checked by the client too, whatever its caller checked: only a
        # fine-grained token, which is plain ASCII.
        "ghp_" + "ZQ9x" * 9,
        "github_pat_short",
        TOKEN + "\n",
        TOKEN + "\r\nInjected: header",
        TOKEN + " x",
        "github_pat_" + "é" * 30,
        "github_pat_" + "\u0100" * 30,
    ],
)
def test_a_token_that_is_not_one_word_is_no_token(token):
    with pytest.raises(ValueError, match="one fine-grained GitHub token") as caught:
        GitHubClient(FakeGitHub(), token=token, owner=OWNER, repo=NAME)
    assert "Injected" not in str(caught.value)


@pytest.mark.parametrize(
    ("owner", "name"),
    [("a/b", "c"), ("ok", "x/../y"), ("ok", ".."), ("-bad", "x"), ("ok", "x.git"), ("ok", "a b")],
)
def test_a_repository_that_is_not_spelled_as_github_spells_one_is_refused(owner, name):
    with pytest.raises(ValueError):
        GitHubClient(FakeGitHub(), token=TOKEN, owner=owner, repo=name)


# ================================================================ the real transport
class _FakeResponse:
    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.status, self._body, self._headers = status, body, headers

    def __enter__(self):
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read1(self, amount: int) -> bytes:
        piece, self._body = self._body[:amount], self._body[amount:]
        return piece

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self._headers.items())


class _FakeSocket:
    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def settimeout(self, seconds: float) -> None:
        self.timeouts.append(seconds)


def _connections(monkeypatch, *, answer=None, fail: Exception | None = None) -> list[dict]:
    """Put a recording connection in the place of ``HTTPSConnection``:
    nothing is opened."""
    opened: list[dict] = []

    class Connection:
        def __init__(self, host, port, *, timeout, context) -> None:
            self.record = {"host": host, "port": port, "context": context, "requests": []}
            opened.append(self.record)

        def connect(self) -> None:
            if fail is not None:
                raise fail
            self.sock = _FakeSocket()
            self.record["socket"] = self.sock

        def request(self, method, path, body=None, headers=None) -> None:
            self.record["requests"].append((method, path, body, headers))

        def getresponse(self):
            return answer

        def close(self) -> None:
            self.record["closed"] = True

    monkeypatch.setattr(github.http.client, "HTTPSConnection", Connection)
    return opened


def test_the_transport_opens_tls_to_api_github_com_and_to_nothing_else(monkeypatch):
    answer = _FakeResponse(200, b'{"ok": true}', {"Content-Type": "application/json"})
    opened = _connections(monkeypatch, answer=answer)
    got = HttpsTransport().send("GET", "/repos/a/b", {"Accept": "x"}, None)
    assert (got.status, got.body, got.headers) == (
        200,
        b'{"ok": true}',
        {"content-type": "application/json"},
    )
    assert len(opened) == 1
    record = opened[0]
    assert (record["host"], record["port"]) == (HOST, 443) == ("api.github.com", 443)
    # The certificate is verified, with the host's name.
    context = record["context"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname is True
    assert record["requests"] == [("GET", "/repos/a/b", None, {"Accept": "x"})]
    assert record["closed"] is True


def test_every_request_is_given_what_is_left_of_one_deadline(monkeypatch):
    answer = _FakeResponse(200, b"{}", {})
    opened = _connections(monkeypatch, answer=answer)
    HttpsTransport(timeout_seconds=7.0).send("GET", "/x", {}, None)
    timeouts = opened[0]["socket"].timeouts
    assert timeouts and all(0 < seconds <= 7.0 for seconds in timeouts)


HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n"
GAP_SECONDS = 0.05


@contextlib.contextmanager
def _dripping(monkeypatch, *, at_once: bytes, dripped: bytes):
    """A server on loopback, in plain HTTP, put in the place of the TLS
    connection: it answers ``at_once`` and then ``dripped`` one byte at a
    time, :data:`GAP_SECONDS` apart. Everything else is the transport's
    own code. (No test here reaches a network: the socket is 127.0.0.1.)"""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def serve() -> None:
        try:
            peer, _address = server.accept()
        except OSError:
            return
        with peer:
            try:
                peer.recv(65_536)
                if at_once:
                    peer.sendall(at_once)
                for byte in dripped:
                    time.sleep(GAP_SECONDS)
                    peer.sendall(bytes([byte]))
            except OSError:
                pass  # the client gave up, which is what is tested

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    def loopback(_host, _port, *, timeout, context):
        return http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)

    monkeypatch.setattr(github.http.client, "HTTPSConnection", loopback)
    try:
        yield
    finally:
        server.close()
        thread.join(timeout=10)


LONG = b'{"full_name": "a/b", "private": true, "padding": "' + b"x" * 200 + b'"}'


@pytest.mark.parametrize(
    ("at_once", "dripped"),
    [
        # The status line and the headers drip.
        (b"", HEAD + b"{}"),
        # The headers arrive at once, and the body drips.
        (HEAD, LONG),
    ],
)
def test_an_answer_that_drips_is_given_up_at_the_deadline(monkeypatch, at_once, dripped):
    """Each byte arrives well within the timeout, and the whole answer
    would take many times the deadline. The deadline is for the whole."""
    assert len(dripped) * GAP_SECONDS > 3.5
    with _dripping(monkeypatch, at_once=at_once, dripped=dripped):
        started = time.monotonic()
        with pytest.raises(TransportFailed) as caught:
            HttpsTransport(timeout_seconds=0.5).send("GET", "/repos/a/b", {"Accept": "x"}, None)
        took = time.monotonic() - started
    assert caught.value.reason == "timeout"
    # Not "a timeout for each byte": that would be the whole 3.5 s and more.
    assert took < 2.5, took


def test_an_answer_that_arrives_in_pieces_within_the_deadline_is_read_whole(monkeypatch):
    body = b'{"ok": true}'
    with _dripping(monkeypatch, at_once=HEAD, dripped=body):
        got = HttpsTransport(timeout_seconds=20.0).send("GET", "/repos/a/b", {}, None)
    assert (got.status, got.body) == (200, body)
    assert got.headers["content-type"] == "application/json"


def test_the_transport_follows_no_redirect(monkeypatch):
    answer = _FakeResponse(302, b"", {"Location": "https://evil.example/steal"})
    opened = _connections(monkeypatch, answer=answer)
    got = HttpsTransport().send("GET", "/repos/a/b", {"Authorization": "Bearer x"}, None)
    # The 302 is an answer like any other, and nothing was opened for it.
    assert got.status == 302 and len(opened) == 1 and len(opened[0]["requests"]) == 1


def test_the_transport_reads_no_more_than_the_bound(monkeypatch):
    answer = _FakeResponse(200, b"x" * (github.MAX_RESPONSE_BYTES + 5000), {})
    _connections(monkeypatch, answer=answer)
    got = HttpsTransport().send("GET", "/x", {}, None)
    assert len(got.body) == github.MAX_RESPONSE_BYTES + 1


@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        (ssl.SSLCertVerificationError("certificate verify failed"), "tls"),
        (ssl.SSLError("handshake"), "tls"),
        (TimeoutError("timed out"), "timeout"),
        (ConnectionRefusedError("refused"), "network"),
        (OSError("unreachable"), "network"),
        (http.client.RemoteDisconnected("gone"), "network"),
    ],
)
def test_a_transport_failure_is_one_word_and_keeps_nothing_of_the_request(
    monkeypatch, raised, reason
):
    _connections(monkeypatch, fail=raised)
    with pytest.raises(TransportFailed) as caught:
        HttpsTransport().send("GET", "/x", {"Authorization": f"Bearer {TOKEN}"}, None)
    error = caught.value
    assert error.reason == reason and str(error) == reason
    assert error.__cause__ is None and error.__suppress_context__ is True


def test_the_transport_takes_no_host_and_no_proxy():
    import inspect

    parameters = set(inspect.signature(HttpsTransport.__init__).parameters)
    assert parameters == {"self", "timeout_seconds"}
    source = inspect.getsource(HttpsTransport)
    assert "HTTPSConnection(\n            HOST, PORT," in source
    # The code, after the class's own description of what it leaves out.
    code = source[source.index("def __init__") :]
    assert "proxy" not in code.lower() and "tunnel" not in code.lower()
    assert "set_tunnel" not in source and "getproxies" not in inspect.getsource(github)


# ================================================================ the texts
def test_the_texts_are_the_harnesss_and_a_persons_words_can_address_nobody():
    requirement = "Add add().\n@octocat please review, closes #12\n```\nfixes #3\n```"
    message, title, body = texts(
        assignment_id="fa_0123456789ab",
        title="Add add() for @octocat, fixes #12 https://github.com/o/r/issues/9",
        requirement=requirement,
        base_commit=BASE,
        base_branch="main",
        files=2,
        patch_sha256="f" * 64,
        verdict="rejected",
    )
    # The title: no mention, no issue number, no URL.
    assert title == (
        "VANTHOR fa_0123456789ab: Add add() for (at)octocat, fixes (#)12 "
        "https: //github.com/o/r/issues/9"
    )
    assert "@" not in title and "#1" not in title and "://" not in title
    assert message.split("\n")[0] == title
    assert "@" not in message and "://" not in message and "fixes #" not in message
    assert "Written by VANTHOR agents. Not reviewed by a person." in message
    # The body: the requirement is inside a fence longer than any run of
    # backticks in it, so its own fence does not end the block.
    assert "has not been reviewed by a person" in body and "`rejected`" in body
    outside, _, rest = body.partition("````text\n")
    inside, _, after = rest.partition("\n````\n")
    assert inside == requirement and "@" not in outside and "@" not in after
    assert "#12" not in outside and "#3" not in after
    assert f"`{'f' * 64}`" in body and BASE in body


def test_a_fence_is_longer_than_any_run_of_backticks_in_the_text():
    assert fenced("plain") == "````text\nplain\n````"
    assert fenced("a ````` b").startswith("``````text\n")
    assert plain_title("a@b #1 x://y") == "a(at)b (#)1 x: //y"


@pytest.mark.parametrize(
    ("title", "plain"),
    [
        # GitHub's other spelling of an issue, in any case.
        ("fixes GH-1", "fixes GH(-)1"),
        ("closes gh-22 and Gh-3", "closes gh(-)22 and Gh(-)3"),
        ("(GH-7)", "(GH(-)7)"),
        # Another repository's issue and commit hold a # or an @.
        ("resolves octo/repo#12", "resolves octo/repo(#)12"),
        ("see octo/repo@a5288e4", "see octo/repo(at)a5288e4"),
        # Not a reference: left as it is.
        ("HIGH-5 and GH-x and GH- 1", "HIGH-5 and GH-x and GH- 1"),
    ],
)
def test_a_title_can_name_no_issue_in_any_spelling(title, plain):
    assert plain_title(title) == plain
    _message, sent, _body = texts(
        assignment_id="fa_0123456789ab",
        title=title,
        requirement="r",
        base_commit=BASE,
        base_branch="main",
        files=1,
        patch_sha256="0" * 64,
        verdict="none",
    )
    assert (plain in sent and title not in sent) or plain == title
    assert _message.splitlines()[0].endswith(plain)


def test_the_digest_is_of_what_is_sent():
    one = plan().digest()
    assert one == plan().digest() and len(one) == 64
    for changed in (
        plan(branch="vanthor/fa_ffffffffffff"),
        plan(base_commit="0" * 40),
        plan(base_branch="dev"),
        plan(message="other\n"),
        plan(title="other"),
        plan(body="other"),
        plan(files=(FileToPush("src/calc.py", ADDED + b"#\n", CALC),)),
        plan(files=(FileToPush("src/other.py", ADDED, CALC),)),
    ):
        assert changed.digest() != one
    assert json.dumps(one)  # a plain string
