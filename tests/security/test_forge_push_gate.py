"""Gate 3 of v0.7 slice 5 (ADR-0022, sections 7, 8, 10 and 20): **Forge
writes to GitHub only when a person typed** ``vanthor forge push`` **and
said yes, only to a branch under** ``vanthor/`` **of one linked
repository, and can't merge, force, delete or move anything there.**

These tests hold the shape of the code, so that a later change that
widens it fails here first and has to change the ADR with it:

* the list of calls Forge can make, as a literal;
* that the one module that speaks to GitHub is imported by the one
  command a person types, and by nothing a worker or a model reaches;
* that the token is read in one function, called once, at a push;
* the order of a push: the question, the intent record, the first call.

What a push does is ``tests/unit/test_forge_github.py`` (the calls),
``tests/unit/test_forge_push.py`` (the store) and
``tests/integration/test_cli_forge_push.py`` (the command). No test here
opens a socket.
"""

from __future__ import annotations

import ast
import inspect
import re
import textwrap
from pathlib import Path

import pytest

from vanthor.cli import forge as forge_cli
from vanthor.cli.secrets import stored_text_secrets
from vanthor.config.settings import Settings
from vanthor.forge import github
from vanthor.memory.forge import PUSH_BRANCH_PREFIX, TRANSITIONS, push_branch
from vanthor.security.secrets import redactor

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "vanthor"
TOKEN = "github_pat_" + "ZQ9xTOKENvalueZQ9x" * 3


def tree_of(relative: str) -> ast.Module:
    return ast.parse((SRC / relative).read_text(encoding="utf-8"))


def modules() -> dict[str, ast.Module]:
    return {
        path.relative_to(SRC).as_posix(): ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted(SRC.rglob("*.py"))
    }


def imported(tree: ast.Module) -> set[str]:
    """Every module a file imports, with ``from a import b`` as both ``a``
    and ``a.b``."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
    return found


def strings(tree: ast.AST) -> list[str]:
    """Every string of the code that is not a docstring."""
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def function(tree: ast.Module, name: str) -> ast.FunctionDef:
    (found,) = [
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    return found


def calls_of(tree: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
    ]


# ================================================================ what can be called
def test_the_calls_forge_can_make_are_this_list_and_no_other():
    """Adding a call fails here until the list, this test and the ADR
    (sections 20.4 and 21.2) agree. There is no PUT or DELETE on it:
    nothing on GitHub can be merged or deleted. Slice 6 added three reads
    of GitHub Actions and the one PATCH: a branch under ``vanthor/`` moved
    forward to a fix round's commit, never forced (the test after this)."""
    assert github.CALLS == (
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
    assert {method for method, _path in github.CALLS} == {"GET", "POST", "PATCH"}
    # Everything of GitHub Actions is read: no run is started, cancelled or
    # run again, and no workflow is dispatched.
    assert [method for method, path in github.CALLS if "/actions" in path] == ["GET"] * 3
    assert [path for method, path in github.CALLS if method == "PATCH"] == [
        "/repos/{owner}/{repo}/git/refs/heads/{branch}"
    ]
    # No call of the check runs API: a fine-grained personal access token
    # can't read it (decision 124), and the token has `Actions: read`.
    assert not [path for _method, path in github.CALLS if "check" in path or "status" in path]
    assert github.HOST == "api.github.com" and github.PORT == 443


def test_the_module_has_no_word_for_a_merge_a_force_or_a_delete():
    tree = tree_of("forge/github.py")
    words = strings(tree)
    for word in words:
        assert word not in {"PUT", "DELETE", "merge_method"}, word
        for part in ("/merge", "/merges", "/reviews", "/requested_reviewers", "/labels"):
            assert part not in word, word
        for part in ("/assignees", "/comments", "/dispatches", "/hooks", "/keys"):
            assert part not in word, word
        for part in ("/rerun", "/cancel", "/approve", "/check-runs", "/check-suites", "/statuses"):
            assert part not in word, word
        # Of GitHub Actions: the three reads of the list, as they are there.
        if "/actions" in word:
            assert ("GET", word) in github.CALLS, word
    # `auto_merge` is said once, and read: the field of a pull request's
    # answer that a fix round's push refuses on (review of slice 6, M3).
    # Nothing is sent with that name.
    assert words.count("auto_merge") == 1
    reader = function(tree, "_why_not_pull")
    assert "pull.get('auto_merge') is not None" in ast.unparse(reader)
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = {key.value for key in node.keys if isinstance(key, ast.Constant)}
            assert "auto_merge" not in keys
    # Slice 6, the one PATCH: in the one function that moves a branch, and
    # `force` is said once in the whole module, as the constant False.
    assert words.count("PATCH") == 2  # the list, and the call
    mover = function(tree, "move_branch")
    assert "PATCH" in strings(mover) and calls_of(mover, "_pushable")
    forced = [
        value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "force"
    ]
    assert words.count("force") == 1 and len(forced) == 1
    assert isinstance(forced[0], ast.Constant) and forced[0].value is False
    assert any(node is forced[0] for node in ast.walk(mover))
    assert len(calls_of(tree, "move_branch")) == 1
    # Every path the code builds starts with the repository it was made for.
    paths = [word for word in words if word.startswith("/") and word != "/"]
    assert paths and all(word.startswith("/repos/") for word in paths), paths


def test_a_pull_request_is_opened_as_a_draft_in_the_one_place_that_opens_one():
    tree = tree_of("forge/github.py")
    drafts = [
        value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "draft"
    ]
    assert len(drafts) == 1
    assert isinstance(drafts[0], ast.Constant) and drafts[0].value is True
    # What is sent with it: no reviewer, no label, no assignee.
    (sent,) = [
        node
        for node in ast.walk(function(tree, "open_draft"))
        if isinstance(node, ast.Dict)
        and any(isinstance(key, ast.Constant) and key.value == "draft" for key in node.keys)
    ]
    assert sorted(key.value for key in sent.keys if isinstance(key, ast.Constant)) == [
        "base",
        "body",
        "draft",
        "head",
        "maintainer_can_modify",
        "title",
    ]


@pytest.mark.parametrize(
    "branch",
    ["main", "master", "vanthor", "Vanthor/x", "refs/heads/vanthor/x", "feature/vanthor/x", ""],
)
def test_no_ref_is_created_outside_vanthors_own_prefix(branch):
    class Never:
        def send(self, *_request):
            raise AssertionError("a request was made")

    client = github.GitHubClient(Never(), token=TOKEN, owner="octo", repo="sandbox-repo")
    with pytest.raises(github.GitHubError):
        client.create_branch("branch", branch, "a" * 40)


def test_the_branch_of_a_push_is_made_from_the_assignments_id_and_nothing_else():
    assert PUSH_BRANCH_PREFIX == "vanthor/"
    assert push_branch("asg_0123456789abcdef") == "vanthor/asg_0123456789abcdef"
    # No argument of the command, no setting and no model names a branch.
    assert [p.name for p in inspect.signature(push_branch).parameters.values()] == ["assignment_id"]
    source = (SRC / "cli" / "forge.py").read_text(encoding="utf-8")
    assert "--branch" not in source and "--base" not in source and "--force" not in source


# ================================================================ who can call
def test_only_the_forge_command_reaches_github():
    """The worker, the runtime, the tools and the agents don't import the
    module that speaks to GitHub, and nothing in ``forge/`` but that
    module (and, slice 6, the one that reads a log from GitHub's log
    storage) opens a connection."""
    speaking = {"forge/github.py", "forge/github_logs.py"}
    users = sorted(
        name
        for name, tree in modules().items()
        if name not in speaking
        and {"vanthor.forge.github", "vanthor.forge.github_logs", "vanthor.forge.github.push"}
        & (imported(tree) | {"vanthor.forge." + n for n in imported(tree) if "." not in n})
    )
    # `forge/ci.py` takes a type of the client (a failed job) and makes
    # text of it: it has no client and opens nothing.
    assert users == ["cli/forge.py", "forge/ci.py"]
    assert imported(tree_of("forge/ci.py")) & {
        "vanthor.forge.github." + name for name in dir(github)
    } == {
        # A type, two numbers and the function that makes a name plain:
        # nothing that holds the client or the token, or reaches anything.
        "vanthor.forge.github.FailedJob",
        "vanthor.forge.github.MAX_FAILED_STEPS",
        "vanthor.forge.github.MAX_NAME_CHARS",
        "vanthor.forge.github.plain_name",
    }
    for name, tree in modules().items():
        if name.startswith("forge/") and name not in speaking:
            assert not {"http", "http.client", "ssl", "socket", "urllib.request"} & imported(tree)
    # And the store's steps of a push, of a look at CI and of a fix round
    # are called by that command only.
    for step in (
        "start_push",
        "finish_push",
        "fail_push",
        "link_github",
        "record_checks",
        "fail_sync",
        "start_fix",
    ):
        callers = sorted(
            name
            for name, tree in modules().items()
            if calls_of(tree, step) and name != "memory/sqlite_forge.py"
        )
        assert callers == ["cli/forge.py"], step


def test_the_transport_is_built_in_one_place_and_only_a_push_or_a_sync_asks_for_it():
    cli = tree_of("cli/forge.py")
    assert len(calls_of(cli, "HttpsTransport")) == 1
    assert calls_of(function(cli, "_github_transport"), "HttpsTransport")
    # Two commands a person types: `forge push` and (slice 6) `forge sync`.
    assert len(calls_of(cli, "_github_transport")) == 2
    assert len(calls_of(cli, "GitHubClient")) == 2
    for command in ("_push", "_sync"):
        assert len(calls_of(function(cli, command), "_github_transport")) == 1, command
        assert len(calls_of(function(cli, command), "GitHubClient")) == 1, command
    for name, tree in modules().items():
        if name not in {"cli/forge.py", "forge/github.py"}:
            assert not calls_of(tree, "HttpsTransport") and not calls_of(tree, "GitHubClient")
        if name not in {"cli/forge.py", "forge/github_logs.py"}:
            assert not calls_of(tree, "HttpsLogFetcher"), name


def test_the_transport_verifies_tls_and_goes_nowhere_but_the_one_host():
    tree = tree_of("forge/github.py")
    source = inspect.getsource(github.HttpsTransport)
    code = source[source.index("def __init__") :]
    assert "ssl.create_default_context()" in code
    for word in ("_create_unverified_context", "CERT_NONE", "check_hostname", "set_tunnel"):
        assert word not in code, word
    assert "HTTPConnection(" not in code
    (made,) = calls_of(tree, "HTTPSConnection")
    # The host is the constant: not an argument, not a setting, and never
    # a Location header.
    assert isinstance(made.args[0], ast.Name) and made.args[0].id == "HOST"
    # Slice 6 reads one Location header, the address of a job's log, in
    # one function, which returns it as text: this module never connects
    # to it, and no redirect is followed (the one connection above).
    assert [word.lower() for word in strings(tree)].count("location") == 1
    assert "location" in strings(function(tree, "log_address"))


def test_every_read_of_an_answer_is_held_to_the_requests_deadline():
    """Review fix M2 (ADR-0022, 20.12): the response is read through the
    reader that gives each ``recv`` only the time that is left, and the
    body in pieces of whatever arrived, never with a ``read(n)`` that
    waits for n bytes."""
    send = ast.parse(textwrap.dedent(inspect.getsource(github.HttpsTransport.send)))
    assigned = [
        node
        for node in ast.walk(send)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Attribute) and t.attr == "response_class" for t in node.targets)
    ]
    assert len(assigned) == 1 and "_TimedResponse" in ast.unparse(assigned[0].value)
    assert calls_of(send, "read1") and not calls_of(send, "read")
    assert calls_of(send, "_within")
    reader = inspect.getsource(github._DeadlineReader.readinto)
    assert reader.index("_within(") < reader.index("readinto(buffer)")


def test_nothing_raised_after_the_intent_goes_unrecorded():
    """Review fix M1: between ``start_push`` and the outcome, every error
    is a recorded failure, and an unknown one's words are not printed."""
    push = function(tree_of("cli/forge.py"), "_push")
    handlers = [
        node
        for node in ast.walk(push)
        if isinstance(node, ast.ExceptHandler)
        and isinstance(node.type, ast.Name)
        and node.type.id == "Exception"
    ]
    assert len(handlers) == 1
    (handler,) = handlers
    assert calls_of(handler, "fail_push")
    printed = " ".join(ast.unparse(call) for call in calls_of(handler, "tell"))
    assert "type(exc).__name__" in printed
    assert "str(exc)" not in printed and "{exc}" not in printed and "exc.args" not in printed
    for name in ("_call", "_said"):
        source = inspect.getsource(getattr(github.GitHubClient, name))
        assert "except (ValueError, RecursionError)" in source, name


def test_the_worker_reads_no_dot_env_and_no_link():
    """Decision 123: the process that runs model-chosen tool calls never
    holds the token, so it has no reader of ``.env`` and no look at the
    table that names the variable."""
    for name in ("cli/worker.py", "cli/forge_run.py", "cli/secrets.py", "cli/agents.py"):
        path = SRC / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for word in ("envfile", "read_variable", "forge_remotes", "get_remote", "token_env"):
            assert word not in text, (name, word)


# ================================================================ the token
def test_the_token_is_read_in_one_function_called_once_at_a_push():
    cli = tree_of("cli/forge.py")
    reads = [
        node for node in ast.walk(cli) if isinstance(node, ast.Attribute) and node.attr == "environ"
    ]
    assert len(reads) == 1
    inside = function(cli, "_token_source")
    assert any(node is reads[0] for node in ast.walk(inside))
    assert len(calls_of(inside, "read_variable")) == len(calls_of(cli, "read_variable")) == 1
    # Once at a push and (slice 6) once at a sync: the two commands that
    # speak to GitHub. `forge fix`, `forge show` and the worker never.
    assert len(calls_of(cli, "_token_source")) == 2
    for command in ("_push", "_sync"):
        assert len(calls_of(function(cli, command), "_token_source")) == 1, command
    assert "getenv" not in (SRC / "cli" / "forge.py").read_text(encoding="utf-8")


def test_nothing_the_store_is_handed_is_the_token():
    """No step of a push takes a token: what is stored is the variable's
    name."""
    from vanthor.memory.sqlite_forge import SQLiteForgeStore

    for step in ("link_github", "start_push", "fail_push", "finish_push"):
        names = set(inspect.signature(getattr(SQLiteForgeStore, step)).parameters)
        assert not {"token", "secret", "authorization", "headers"} & names, step
    assert "token_env" in inspect.signature(SQLiteForgeStore.link_github).parameters
    cli = tree_of("cli/forge.py")
    for step in ("start_push", "fail_push", "finish_push"):
        for call in calls_of(cli, step):
            passed = {
                node.id for part in (*call.args, *call.keywords) for node in ast.walk(part)
                if isinstance(node, ast.Name)
            }  # fmt: skip
            assert "token" not in passed, step


def test_a_token_in_the_environment_is_redacted_from_what_a_run_stores(monkeypatch, tmp_path):
    """The worker is never handed the token, and if the variable is set
    where it runs, the value is still one of the secrets its stored text
    is cleaned of."""
    monkeypatch.setenv("VANTHOR_SANDBOX_TOKEN", TOKEN)
    settings = Settings.from_env({"VANTHOR_DB_PATH": str(tmp_path / "vanthor.db")})
    known = stored_text_secrets(settings, None)()
    assert TOKEN in known
    assert TOKEN not in redactor(known)(f"GitHub said: Authorization: Bearer {TOKEN} is bad")


def test_the_token_is_not_a_setting_and_is_not_named_outside_the_push():
    assert not [
        name for name in Settings.model_fields if "github" in name or name.endswith("token")
    ]
    allowed = {
        "cli/forge.py",
        "memory/forge.py",
        "memory/sqlite.py",
        "memory/sqlite_forge.py",
    }
    for name, tree in modules().items():
        if name not in allowed:
            assert not any("token_env" in word for word in strings(tree)), name
            assert "token_env" not in {
                node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            }, name


# ================================================================ the order
def test_a_push_asks_then_records_the_intent_then_calls_github():
    source = inspect.getsource(forge_cli._push)
    body = source[source.index('"""', source.index('"""') + 3) :]
    order = [
        body.index("_token_source("),
        body.index("_confirmed_in_person("),
        body.index("writer.start_push("),
        body.index("github.GitHubClient("),
        body.index("github.push("),
        body.index("writer.finish_push("),
    ]
    assert order == sorted(order)
    for once in (
        "_confirmed_in_person(",
        "writer.start_push(",
        "github.push(",
        "writer.finish_push(",
    ):
        assert body.count(once) == 1, once
    # Nothing is asked of GitHub by any other function of the command but
    # (slice 6) `forge sync` and the helper it settles a started push
    # with, which only read. A helper that builds what a push would send
    # names the client's types and asks nothing.
    cli = tree_of("cli/forge.py")
    uses: dict[str, set[str]] = {}
    for node in ast.walk(cli):
        if isinstance(node, ast.FunctionDef):
            for call in ast.walk(node):
                if (
                    isinstance(call, ast.Attribute)
                    and isinstance(call.value, ast.Name)
                    and call.value.id == "github"
                    and call.attr
                    not in {"Transport", "GitHubError", "FileToPush", "PushPlan", "Pushed"}
                ):
                    uses.setdefault(node.name, set()).add(call.attr)
    assert uses == {
        "_github_transport": {"HttpsTransport"},
        "_push_plan": {"texts"},
        "_push": {"GitHubClient", "push"},
        "_sync": {"GitHubClient", "read_checks", "read_logs"},
        "_settle": {"GitHubClient", "find_pushed"},
    }
    # `_settle` names the client as the type of an argument and makes none.
    assert not calls_of(function(cli, "_settle"), "GitHubClient")


def test_a_sync_only_reads_and_never_asks_and_records_what_it_read():
    """Slice 6 (section 21): `forge sync` is typed by a person, reads, and
    writes one audit record after. Nothing it calls of the client can
    change anything on GitHub."""
    tree = tree_of("forge/github.py")
    writes = {"create_blob", "create_tree", "create_commit", "create_branch", "open_draft"}
    writes.add("move_branch")
    methods = {
        node.name: {
            constant.value
            for call in calls_of(node, "_call") + calls_of(node, "_send")
            for constant in ast.walk(call)
            if isinstance(constant, ast.Constant) and constant.value in {"GET", "POST", "PATCH"}
        }
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
    }
    assert {name for name, sent in methods.items() if sent - {"GET"}} == writes
    reading = ("read_checks", "read_logs", "find_pushed", "_read_base", "_round_pull")
    for name in reading:
        asked = {
            node.attr
            for node in ast.walk(function(tree, name))
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "client"
        }
        assert asked and not asked & writes, name
        assert not calls_of(function(tree, name), "push"), name
    source = inspect.getsource(forge_cli._sync)
    body = source[source.index('"""', source.index('"""') + 3) :]
    # No question: typing the command is the consent, and it changes
    # nothing on GitHub.
    assert "_confirmed" not in body and "github.push(" not in body
    assert body.index("_token_source(") < body.index("github.GitHubClient(")
    assert body.index("github.read_checks(") < body.index("writer.record_checks(")
    # The log's host is asked only behind the flag a person typed.
    assert body.count("_log_fetcher(") == 1
    guarded = [
        node
        for node in ast.walk(function(tree_of("cli/forge.py"), "_sync"))
        if isinstance(node, ast.If) and calls_of(node, "_log_fetcher")
    ]
    assert guarded and all("args.logs" in ast.unparse(node.test) for node in guarded[-1:])
    assert any(ast.unparse(node.test).startswith("args.logs and") for node in guarded)


def test_a_log_is_fetched_without_the_token_from_githubs_log_storage_only():
    from vanthor.forge import github_logs

    tree = tree_of("forge/github_logs.py")
    words = [word.lower() for word in strings(tree)]
    for word in words:
        for part in ("authorization", "bearer", "token", "cookie", "api.github.com"):
            assert part not in word, word
    # The hosts are these two suffixes, each with its leading dot: a host
    # that only ends in the same letters is not one of them.
    assert github_logs.LOG_HOST_SUFFIXES == (
        ".actions.githubusercontent.com",
        ".blob.core.windows.net",
    )
    source = inspect.getsource(github_logs.HttpsLogFetcher)
    assert "ssl.create_default_context()" in source
    for word in ("_create_unverified_context", "CERT_NONE", "check_hostname", "set_tunnel"):
        assert word not in source, word
    (made,) = calls_of(tree, "HTTPSConnection")
    assert "HTTPConnection(" not in source and "443" in ast.unparse(made)
    # One request, a GET, and no redirect is followed from there.
    requests = calls_of(tree, "request")
    assert len(requests) == 1 and ast.unparse(requests[0].args[0]) == "'GET'"
    assert "location" not in words
    names = [p for p in inspect.signature(github_logs.HttpsLogFetcher.fetch).parameters]
    assert names == ["self", "address"]
    # The client's token is not something this module can import.
    assert imported(tree) & {"vanthor.forge.github.GitHubClient", "vanthor.forge.github"} == {
        "vanthor.forge.github"
    }
    for name in ("GitHubClient", "HttpsTransport", "push", "find_pushed"):
        assert f"vanthor.forge.github.{name}" not in imported(tree), name


def test_a_fix_round_is_started_by_a_person_and_speaks_to_nobody():
    """Slice 6: `forge fix` reads what `forge sync` stored. It holds no
    token and makes no request, and it asks before it queues a task."""
    cli = tree_of("cli/forge.py")
    fix = function(cli, "_fix")
    for name in ("_token_source", "_github_transport", "_log_fetcher", "GitHubClient"):
        assert not calls_of(fix, name), name
    source = inspect.getsource(forge_cli._fix)
    body = source[source.index('"""', source.index('"""') + 3) :]
    assert "settings.forge_runs" in body
    order = [
        body.index("_print_data("),
        body.index("_confirmed_in_person("),
        body.index(".start_fix("),
    ]
    assert order == sorted(order) and body.count(".start_fix(") == 1
    # The worker never starts one: a round follows a person's command.
    for name in ("cli/worker.py", "cli/forge_run.py", "runtime/loop.py"):
        path = SRC / name
        if path.exists():
            text = path.read_text(encoding="utf-8")
            assert "start_fix" not in text and "record_checks" not in text, name


def test_a_pushed_assignment_goes_on_only_by_what_a_person_read_or_started():
    # Slice 6: after a push, the states of what `forge sync` read. Back to
    # work only from a failed CI result (`forge fix`), and to `pushed`
    # again only by a push or a later look.
    assert TRANSITIONS["pushed"] == {"checks_failed", "checks_passed", "cancelled"}
    assert TRANSITIONS["checks_failed"] == {"working", "checks_passed", "pushed", "cancelled"}
    assert TRANSITIONS["checks_passed"] == {"checks_failed", "pushed", "cancelled"}
    assert "pushed" in TRANSITIONS["ready"]
    assert [state for state, after in TRANSITIONS.items() if "working" in after] == [
        "plan_ready",
        "checks_failed",
    ]
    # Nothing leads to `merged`: VANTHOR has no such state and no such call.
    assert "merged" not in TRANSITIONS and not any("merged" in to for to in TRANSITIONS.values())


def test_no_model_is_given_a_tool_that_pushes():
    """The tools of an assignment are the four file tools. Nothing with a
    name of GitHub's is a tool, a rule or an agent's permission."""
    from vanthor.memory.forge import FILE_TOOLS

    assert sorted(FILE_TOOLS) == ["repo_list", "repo_read", "repo_search", "repo_write"]
    for name in ("forge/tools.py", "cli/forge_run.py", "cli/worker.py"):
        text = (SRC / name).read_text(encoding="utf-8")
        assert "github" not in text.lower(), name
        assert not re.search(r"\bpush\b", text), name


# ================================================================ the documents
def test_the_rules_are_written_where_an_agent_reads_them():
    agents = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    for said in ("forge/github.py", "tests/security/test_forge_push_gate.py", "forge push"):
        assert said in agents, said
    security = (REPO / "SECURITY.md").read_text(encoding="utf-8")
    assert "api.github.com" in security and "fine-grained" in security
    example = (REPO / ".env.example").read_text(encoding="utf-8")
    assert "VANTHOR_SANDBOX_TOKEN" in example
    # The example holds no token and no line that sets one.
    assert "github_pat_" not in example.replace("github_pat_...", "")
    assert not re.findall(r"^\s*VANTHOR_\w*TOKEN\s*=", example, flags=re.MULTILINE)
