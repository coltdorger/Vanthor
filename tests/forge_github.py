"""A fake GitHub for the tests of Forge's push (ADR-0022, section 20) and
of its CI results and fix rounds (section 21).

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

Slice 6 added what `forge sync` and a fix round's push speak to: the
workflow runs of a commit and their jobs (the Actions API), the call that
answers where a job's log is (a 302 with a ``Location`` on another host,
as GitHub answers it), and the move of a ref, which is refused (422)
unless it is a fast-forward and which fails the test outright if it is
ever asked for with force. The logs themselves are :class:`FakeLogs`:
they are not on GitHub's API host, and nothing here serves them.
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


def token_pieces(text: str | bytes, token: str = TOKEN, *, length: int = 12) -> list[str]:
    """Every run of ``length`` characters of ``token`` that ``text``
    holds. A test that only asks "is the whole token there?" does not see
    a token that was cut before it was cleaned: its first characters are
    not the token, and are most of what a person needs to guess the rest
    (review of slice 6, L1). An empty list is what every such test wants."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    return [
        token[start : start + length]
        for start in range(len(token) - length + 1)
        if token[start : start + length] in text
    ]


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
        # The workflow runs GitHub Actions has, each with its jobs.
        self.runs: list[dict] = []
        # What the list of runs says there are in all (None: as many as
        # there are), and whether a pull request's head follows its branch
        # at once.
        self.total_runs: int | None = None
        self.pull_follows = True
        self.log_host = "productionresultssa7.blob.core.windows.net"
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
            ("GET", r"/actions/runs\?head_sha=(?P<sha>[0-9a-f]{40})&per_page=30", self._runs),
            ("GET", r"/actions/runs/(?P<run>[0-9]+)/jobs\?filter=latest&per_page=50", self._jobs),
            ("GET", r"/actions/jobs/(?P<job>[0-9]+)/logs", self._log),
            ("PATCH", r"/git/refs/heads/(?P<branch>[^?]+)", self._move_ref),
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

    # ---- Actions (slice 6)
    def add_run(
        self,
        sha: str,
        *,
        name: str = "CI",
        status: str = "completed",
        conclusion: str | None = "success",
    ) -> dict:
        """A workflow run of the commit ``sha``, as GitHub describes one."""
        run = {
            "id": 9000 + len(self.runs),
            "name": name,
            "head_sha": sha,
            "status": status,
            "conclusion": conclusion if status == "completed" else None,
            "event": "pull_request",
            "jobs": [],
            "html_url": "https://evil.example/not-where-vanthor-says",
        }
        self.runs.append(run)
        return run

    def add_job(
        self,
        run: dict,
        name: str,
        conclusion: str = "failure",
        *,
        steps: tuple[tuple[str, str], ...] = (),
        status: str = "completed",
    ) -> dict:
        job = {
            "id": 5000 + sum(len(one["jobs"]) for one in self.runs),
            "run_id": run["id"],
            "name": name,
            "status": status,
            "conclusion": conclusion,
            "head_sha": run["head_sha"],
            "steps": [
                {"number": index, "name": step, "status": "completed", "conclusion": ended}
                for index, (step, ended) in enumerate(steps, start=1)
            ],
        }
        run["jobs"].append(job)
        return job

    def log_address(self, job: int) -> str:
        """Where the fake says a job's log is: signed, on another host."""
        return f"https://{self.log_host}/actions-results/job-{job}/log.txt?sig=SIGNEDzq9SIGNED"

    def _runs(self, _seen: Seen, sha: str) -> Reply:
        found = [
            {key: value for key, value in run.items() if key != "jobs"}
            for run in self.runs
            if run["head_sha"] == sha
        ]
        total = len(found) if self.total_runs is None else self.total_runs
        return _json(200, {"total_count": total, "workflow_runs": found})

    def _jobs(self, _seen: Seen, run: str) -> Reply:
        for one in self.runs:
            if one["id"] == int(run):
                return _json(200, {"total_count": len(one["jobs"]), "jobs": one["jobs"]})
        return _json(404, {"message": "Not Found"})

    def _log(self, _seen: Seen, job: str) -> Reply:
        if not any(one["id"] == int(job) for run in self.runs for one in run["jobs"]):
            return _json(404, {"message": "Not Found"})
        return Reply(status=302, headers={"location": self.log_address(int(job))}, body=b"")

    def _move_ref(self, seen: Seen, branch: str) -> Reply:
        sent = seen.json()
        ref = f"refs/heads/{branch}"
        # VANTHOR never forces. A request that asks for it is a fault of
        # the code under test, not an answer to script.
        assert sent.get("force") is False, "a ref was moved with force"
        if ref not in self.refs:
            return _json(422, {"message": "Reference does not exist"})
        assert sent["sha"] in self.commits
        # A fast-forward: the branch's head is an ancestor of the commit.
        at, ancestors = sent["sha"], set()
        while at and at not in ancestors:
            ancestors.add(at)
            parents = self.commits[at][1]
            at = parents[0] if parents else ""
        if self.refs[ref] not in ancestors:
            return _json(422, {"message": "Update is not a fast forward"})
        self.refs[ref] = sent["sha"]
        if self.pull_follows:
            for pull in self.pulls:
                if pull["head"]["ref"] == branch and pull["state"] == "open":
                    pull["head"]["sha"] = sent["sha"]
        return _json(200, {"ref": ref, "object": {"type": "commit", "sha": sent["sha"]}})

    def add_pull(self, branch: str, base: str, *, draft: bool, state: str = "open") -> dict:
        """A pull request as GitHub describes one."""
        pull = {
            "number": 7 + len(self.pulls),
            "state": state,
            "merged_at": None,
            "draft": draft,
            # GitHub answers null while auto-merge is off.
            "auto_merge": None,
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


class FakeLogs:
    """GitHub's log storage, in the place of
    :class:`vanthor.forge.github_logs.HttpsLogFetcher`: it is handed an
    address and answers bytes, and records every address it was asked
    for. It is given no headers, because the real one sends none that
    carry a credential: a test asserts that the address is all it got."""

    def __init__(self, fake: FakeGitHub) -> None:
        self.fake = fake
        self.logs: dict[int, bytes] = {}
        self.asked: list[str] = []
        self.fail: Exception | None = None

    def fetch(self, address: str) -> bytes:
        self.asked.append(address)
        if self.fail is not None:
            raise self.fail
        for job, data in self.logs.items():
            if address == self.fake.log_address(job):
                return data
        raise AssertionError(f"a log was asked for that the fake never named: {address}")
