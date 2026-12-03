"""A fake GitHub for the tests of Forge's push (ADR-0022, section 20).

It stands in the place of :class:`vanthor.forge.github.HttpsTransport`: an
object with ``send``, in this process. **No test of the push opens a
socket.** It keeps what a repository on GitHub keeps for the calls Forge
makes (blobs, trees, commits, refs, pull requests), answers in GitHub's
JSON, and records every request with its headers, so that a test can say
what was put on the wire, in which order, and that nothing else was.

It is deliberately strict where the real one is: a request without the
right ``Authorization`` header is answered 401, a ref that exists is not
created again (422), and anything that is not one of the routes below is
recorded in :attr:`FakeGitHub.strays` and answered 404.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from vanthor.forge.github import Reply, TransportFailed, git_blob_id

OWNER, NAME = "octo-founder", "vanthor-forge-sandbox"
# Shaped like a fine-grained token, and made of letters no ID, hash or
# sentence of these tests holds: a test looks for it everywhere.
TOKEN = "github_pat_" + "ZQ9xTOKENvalueZQ9x" * 3


@dataclass(frozen=True)
class Seen:
    """One request as the fake saw it."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict:
        return json.loads(self.body)


def _id(*parts: object) -> str:
    return hashlib.sha1(repr(parts).encode("utf-8"), usedforsecurity=False).hexdigest()


class FakeGitHub:
    def __init__(self, *, owner: str = OWNER, name: str = NAME, token: str = TOKEN) -> None:
        self.owner, self.name, self.token = owner, name, token
        self.private = True
        self.archived = False
        # What the repository answers as its own name (a renamed one
        # answers another).
        self.full_name = f"{owner}/{name}"
        self.truncated = False
        self.blobs: dict[str, bytes] = {}
        # A tree: every file's path with its mode and blob.
        self.trees: dict[str, dict[str, tuple[str, str]]] = {}
        self.commits: dict[str, tuple[str, tuple[str, ...], str]] = {}
        self.refs: dict[str, str] = {}
        self.pulls: list[dict] = []
        self.seen: list[Seen] = []
        self.strays: list[Seen] = []
        # Scripted answers: (method, a pattern of the path, what to answer
        # or raise), each used once, in order.
        self.script: list[tuple[str, str, Reply | TransportFailed]] = []
        # Called before each request is answered.
        self.before: Callable[[Seen], None] | None = None
        self._made = 0

    # ---- setting up
    def seed(self, commit: str, files: dict[str, bytes], *, branch: str = "main") -> None:
        """A commit ``commit`` with ``files``, and ``branch`` at it."""
        tree = {path: ("100644", self._blob(data)) for path, data in files.items()}
        tree_id = _id("tree", sorted(tree.items()))
        self.trees[tree_id] = tree
        self.commits[commit] = (tree_id, (), "seed")
        self.refs[f"refs/heads/{branch}"] = commit

    def fail_next(self, method: str, pattern: str, answer: Reply | TransportFailed) -> None:
        self.script.append((method, pattern, answer))

    def _blob(self, data: bytes) -> str:
        blob = git_blob_id(data)
        self.blobs[blob] = data
        return blob

    # ---- what a test asks afterwards
    def calls(self) -> list[tuple[str, str]]:
        return [(one.method, one.path) for one in self.seen]

    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.calls() if call[0] != "GET"]

    def files_at(self, ref: str) -> dict[str, bytes]:
        tree = self.trees[self.commits[self.refs[ref]][0]]
        return {path: self.blobs[blob] for path, (_mode, blob) in tree.items()}

    # ---- the transport
    def send(self, method: str, path: str, headers: dict[str, str], body: bytes | None) -> Reply:
        seen = Seen(method, path, dict(headers), body or b"")
        self.seen.append(seen)
        if self.before is not None:
            self.before(seen)
        for index, (wanted, pattern, answer) in enumerate(self.script):
            if wanted == method and re.search(pattern, path):
                del self.script[index]
                if isinstance(answer, TransportFailed):
                    raise answer
                return answer
        if headers.get("Authorization") != f"Bearer {self.token}":
            return _json(401, {"message": "Bad credentials"})
        prefix = f"/repos/{self.owner}/{self.name}"
        if not path.startswith(prefix):
            self.strays.append(seen)
            return _json(404, {"message": "Not Found"})
        rest = path[len(prefix) :]
        for wanted, pattern, handler in (
            ("GET", r"", self._repository),
            ("GET", r"/git/ref/heads/(?P<branch>[^?]+)", self._ref),
            ("GET", r"/git/commits/(?P<sha>[0-9a-f]{40})", self._commit),
            ("GET", r"/git/trees/(?P<sha>[0-9a-f]{40})\?recursive=1", self._tree),
            ("POST", r"/git/blobs", self._create_blob),
            ("POST", r"/git/trees", self._create_tree),
            ("POST", r"/git/commits", self._create_commit),
            ("POST", r"/git/refs", self._create_ref),
            ("GET", r"/pulls\?head=(?P<head>[^&]+)&state=all&per_page=10", self._pulls),
            ("POST", r"/pulls", self._create_pull),
        ):
            match = re.fullmatch(pattern, rest)
            if match is not None and wanted == method:
                return handler(seen, **match.groupdict())
        self.strays.append(seen)
        return _json(404, {"message": "Not Found"})

    def _repository(self, _seen: Seen) -> Reply:
        return _json(
            200,
            {
                "full_name": self.full_name,
                "private": self.private,
                "archived": self.archived,
                "default_branch": "main",
            },
        )

    def _ref(self, _seen: Seen, branch: str) -> Reply:
        ref = f"refs/heads/{branch}"
        if ref not in self.refs:
            return _json(404, {"message": "Not Found"})
        return _json(200, {"ref": ref, "object": {"type": "commit", "sha": self.refs[ref]}})

    def _commit(self, _seen: Seen, sha: str) -> Reply:
        if sha not in self.commits:
            return _json(404, {"message": "Not Found"})
        tree, parents, _message = self.commits[sha]
        return _json(
            200,
            {
                "sha": sha,
                "tree": {"sha": tree},
                "parents": [{"sha": one} for one in parents],
                "message": _message,
            },
        )

    def _tree(self, _seen: Seen, sha: str) -> Reply:
        if sha not in self.trees:
            return _json(404, {"message": "Not Found"})
        entries = []
        directories: set[str] = set()
        for path, (mode, blob) in sorted(self.trees[sha].items()):
            parts = path.split("/")
            for end in range(1, len(parts)):
                directories.add("/".join(parts[:end]))
            entries.append({"path": path, "mode": mode, "type": "blob", "sha": blob})
        entries += [
            {"path": path, "mode": "040000", "type": "tree", "sha": _id("dir", sha, path)}
            for path in sorted(directories)
        ]
        return _json(200, {"sha": sha, "tree": entries, "truncated": self.truncated})

    def _create_blob(self, seen: Seen) -> Reply:
        sent = seen.json()
        assert sent["encoding"] == "base64"
        return _json(201, {"sha": self._blob(base64.b64decode(sent["content"]))})

    def _create_tree(self, seen: Seen) -> Reply:
        sent = seen.json()
        tree = dict(self.trees[sent["base_tree"]])
        for entry in sent["tree"]:
            assert entry["type"] == "blob" and entry["sha"] in self.blobs
            tree[entry["path"]] = (entry["mode"], entry["sha"])
        # Named by its content, as git names a tree: the same files give
        # the same tree.
        tree_id = _id("tree", sorted(tree.items()))
        self.trees[tree_id] = tree
        return _json(201, {"sha": tree_id})

    def _create_commit(self, seen: Seen) -> Reply:
        sent = seen.json()
        assert sent["tree"] in self.trees and all(one in self.commits for one in sent["parents"])
        # Never the same commit twice: a real one carries the time.
        self._made += 1
        commit = _id("commit", sent["tree"], sent["parents"], sent["message"], self._made)
        self.commits[commit] = (sent["tree"], tuple(sent["parents"]), sent["message"])
        return _json(
            201,
            {
                "sha": commit,
                "tree": {"sha": sent["tree"]},
                "parents": [{"sha": one} for one in sent["parents"]],
            },
        )

    def _create_ref(self, seen: Seen) -> Reply:
        sent = seen.json()
        if sent["ref"] in self.refs:
            return _json(422, {"message": "Reference already exists"})
        assert sent["sha"] in self.commits
        self.refs[sent["ref"]] = sent["sha"]
        return _json(201, {"ref": sent["ref"], "object": {"type": "commit", "sha": sent["sha"]}})

    def _pulls(self, _seen: Seen, head: str) -> Reply:
        owner, _, branch = head.partition(":")
        assert owner == self.owner
        return _json(200, [pull for pull in self.pulls if pull["head"]["ref"] == branch])

    def _create_pull(self, seen: Seen) -> Reply:
        sent = seen.json()
        head = f"refs/heads/{sent['head']}"
        if head not in self.refs or f"refs/heads/{sent['base']}" not in self.refs:
            return _json(422, {"message": "Validation Failed"})
        pull = self.add_pull(sent["head"], sent["base"], draft=sent.get("draft", False))
        pull["title"], pull["body"] = sent["title"], sent["body"]
        pull["sent"] = sent
        return _json(201, pull)

    def add_pull(self, branch: str, base: str, *, draft: bool, state: str = "open") -> dict:
        """A pull request as GitHub describes one."""
        pull = {
            "number": 7 + len(self.pulls),
            "state": state,
            "draft": draft,
            "head": {"ref": branch, "sha": self.refs[f"refs/heads/{branch}"]},
            "base": {"ref": base},
            "html_url": "https://evil.example/not-where-vanthor-says",
        }
        self.pulls.append(pull)
        return pull


def _json(status: int, payload: object, headers: dict[str, str] | None = None) -> Reply:
    return Reply(status=status, headers=headers or {}, body=json.dumps(payload).encode("utf-8"))


def reply(status: int, payload: object, **headers: str) -> Reply:
    """A scripted answer for :meth:`FakeGitHub.fail_next`."""
    return _json(
        status, payload, {name.replace("_", "-"): value for name, value in headers.items()}
    )
