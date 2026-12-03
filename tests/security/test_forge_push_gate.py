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
    (section 20.4) agree. There is no PATCH, PUT or DELETE on it: nothing
    on GitHub can be changed in place, merged or deleted."""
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
    )
    assert {method for method, _path in github.CALLS} == {"GET", "POST"}
    assert github.HOST == "api.github.com" and github.PORT == 443


def test_the_module_has_no_word_for_a_merge_a_force_or_a_delete():
    words = strings(tree_of("forge/github.py"))
    for word in words:
        assert word not in {"PATCH", "PUT", "DELETE", "force", "merge_method", "auto_merge"}, word
        for part in ("/merge", "/merges", "/reviews", "/requested_reviewers", "/labels"):
            assert part not in word, word
        for part in ("/assignees", "/comments", "/dispatches", "/actions", "/hooks", "/keys"):
            assert part not in word, word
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
    module opens a connection."""
    users = sorted(
        name
        for name, tree in modules().items()
        if name != "forge/github.py"
        and {"vanthor.forge.github", "vanthor.forge.github.push"} & imported(tree)
    )
    assert users == ["cli/forge.py"]
    for name, tree in modules().items():
        if name.startswith("forge/") and name != "forge/github.py":
            assert not {"http", "http.client", "ssl", "socket", "urllib.request"} & imported(tree)
    # And the store's steps of a push are called by that command only.
    for step in ("start_push", "finish_push", "fail_push", "link_github"):
        callers = sorted(
            name
            for name, tree in modules().items()
            if calls_of(tree, step) and name != "memory/sqlite_forge.py"
        )
        assert callers == ["cli/forge.py"], step


def test_the_transport_is_built_in_one_place_and_only_a_push_asks_for_it():
    cli = tree_of("cli/forge.py")
    assert len(calls_of(cli, "HttpsTransport")) == 1
    assert calls_of(function(cli, "_github_transport"), "HttpsTransport")
    assert len(calls_of(cli, "_github_transport")) == 1
    assert calls_of(function(cli, "_push"), "_github_transport")
    assert len(calls_of(cli, "GitHubClient")) == 1
    for name, tree in modules().items():
        if name not in {"cli/forge.py", "forge/github.py"}:
            assert not calls_of(tree, "HttpsTransport") and not calls_of(tree, "GitHubClient")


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
    assert "location" not in [word.lower() for word in strings(tree)]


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
    assert len(calls_of(cli, "_token_source")) == 1
    assert calls_of(function(cli, "_push"), "_token_source")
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
        body.index("_confirmed("),
        body.index("writer.start_push("),
        body.index("github.GitHubClient("),
        body.index("github.push("),
        body.index("writer.finish_push("),
    ]
    assert order == sorted(order)
    for once in ("_confirmed(", "writer.start_push(", "github.push(", "writer.finish_push("):
        assert body.count(once) == 1, once
    # Nothing is asked of GitHub by any other function of the command.
    cli = tree_of("cli/forge.py")
    for node in ast.walk(cli):
        if isinstance(node, ast.FunctionDef) and node.name not in {"_push", "_github_transport"}:
            for call in ast.walk(node):
                if isinstance(call, ast.Attribute) and isinstance(call.value, ast.Name):
                    assert call.value.id != "github" or call.attr in {"Transport"}, node.name


def test_a_pushed_assignment_goes_nowhere_but_cancelled():
    assert TRANSITIONS["pushed"] == {"cancelled"}
    assert "pushed" in TRANSITIONS["ready"]
    assert [state for state, after in TRANSITIONS.items() if "pushed" in after] == ["ready"]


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
