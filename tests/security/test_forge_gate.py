"""The gate of v0.7 slice 1 (ADR-0022): **only a person approves an
assignment, and nothing a model or a tool does can approve one or change a
requirement.**

One test goes through the real CLI in separate processes with no terminal,
sharing one database file: a person registers a checkout and stores a
requirement, and the approval is refused until it is given with the hash of
the text that was shown. After it, nothing is queued and nothing in the
checkout has changed.

The rest is read from the source: who can reach the store that approves,
what its statements can do, and what the code that reads ``.git`` can do.

Nothing here runs git, and nothing waits for a moment of the clock.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from tests.forge_helpers import COMMIT, make_checkout
from vanthor.cli import forge as forge_cli
from vanthor.cli.main import build_parser
from vanthor.forge import checkout as forge_checkout
from vanthor.memory import sqlite_forge
from vanthor.memory.forge import FREE_OF_CHECKOUT, TRANSITIONS
from vanthor.memory.sqlite import MIGRATIONS
from vanthor.security.secrets import RESERVED_VARIABLES
from vanthor.tools.builtin import builtin_registry

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "vanthor"
DEADLINE_SECONDS = 180
REQUIREMENT = "ZQX requirement sentinel: add a function that adds two numbers.\n"
# How code would name anything of Forge. (Not the English word: "a forged delimiter".)
_FORGE_NAMES = r"sqlite_forge|memory\.forge|vanthor\.forge|forge_repos|forge_assignments|ForgeStore"


class Vanthor:
    """The real CLI, each call a new process with no terminal."""

    def __init__(self, tmp_path: Path) -> None:
        self.cwd = tmp_path
        self.db = tmp_path / "state" / "vanthor.db"
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("VANTHOR_", "ANTHROPIC_", "OPENAI_", "OLLAMA_"))
            and key not in RESERVED_VARIABLES
        } | {
            "VANTHOR_DB_PATH": str(self.db),
            "VANTHOR_WORKSPACE_ID": "ops",
            "PYTHONPATH": str(REPO / "src"),
            "PYTHONIOENCODING": "utf-8",
        }

    def __call__(self, *argv: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - a fixed interpreter and test-chosen arguments
            [sys.executable, "-m", "vanthor", *argv],
            env=self.env,
            cwd=self.cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=DEADLINE_SECONDS,
            check=False,
            text=True,
            encoding="utf-8",
        )

    def ok(self, *argv: str) -> str:
        result = self(*argv)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def shown(self, *argv: str) -> dict:
        return json.loads(self.ok(*argv, "--json"))


def _files(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# ================================================================ the gate
def test_an_assignment_is_approved_only_by_a_person_who_was_shown_it(tmp_path):
    vanthor = Vanthor(tmp_path)
    checkout = make_checkout(tmp_path / "forge-checkout")
    (checkout / "src").mkdir()
    (checkout / "src" / "calc.py").write_text("# nothing yet\n", encoding="utf-8")
    before = _files(checkout)
    (tmp_path / "req.md").write_text(REQUIREMENT, encoding="utf-8")
    for agent in ("planner", "coder", "reviewer"):
        vanthor.ok("agents", "create", agent, "--yes")

    # Gate 0: with nobody to ask, a registration needs --yes.
    add = ("forge", "repo", "add", "sandbox", "--path", str(checkout), "--writable", "src/**",
           "--planner", "planner", "--coder", "coder", "--reviewer", "reviewer")  # fmt: skip
    refused = vanthor(*add)
    assert refused.returncode == 1 and "no terminal to ask on" in refused.stderr
    assert vanthor.shown("forge", "repo", "list")["repos"] == []
    vanthor.ok(*add, "--yes")

    created = vanthor.shown(
        "forge", "assign", "create", "sandbox", "--title", "Add add()",
        "--requirement-file", "req.md",
    )  # fmt: skip
    assignment = created["id"]
    assert created["status"] == "draft" and "sha256" not in created

    # Gate 1. Nobody to ask: nothing.
    refused = vanthor("forge", "assign", "approve", assignment)
    assert refused.returncode == 1 and "Nothing was changed" in refused.stderr
    # --yes alone: nothing, and nothing of the text is even printed.
    refused = vanthor("forge", "assign", "approve", assignment, "--yes")
    assert refused.returncode == 2 and "--yes needs --sha256" in refused.stderr
    assert "ZQX" not in refused.stderr
    # A hash that was guessed, or taken from a list: nothing.
    listed = vanthor.ok("forge", "assign", "list", "--json") + vanthor.ok("forge", "assign", "list")
    assert not re.search(r"[0-9a-f]{64}", listed)
    refused = vanthor("forge", "assign", "approve", assignment, "--yes", "--sha256", "0" * 64)
    assert refused.returncode == 2
    assert vanthor.shown("forge", "assign", "show", assignment)["status"] == "draft"

    # The hash comes with the text, and only with it.
    shown = vanthor.shown("forge", "assign", "show", assignment)
    digest = hashlib.sha256(REQUIREMENT.strip().encode()).hexdigest()
    assert shown["sha256"] == digest and shown["requirement"] == REQUIREMENT.strip()
    approved = vanthor("forge", "assign", "approve", assignment, "--yes", "--sha256", digest)
    assert approved.returncode == 0, approved.stderr
    assert "ZQX requirement sentinel" in approved.stderr and COMMIT in approved.stderr
    after = vanthor.shown("forge", "assign", "show", assignment)
    assert after["status"] == "approved" and after["approval"]["base_commit"] == COMMIT
    assert after["requirement"] == REQUIREMENT.strip()

    # The trail: every step is a person's, and the log holds no text and no path.
    trail = [
        record
        for record in vanthor.shown("audit", "list", "--limit", "100")["records"]
        if record["type"].startswith("forge.")
    ]
    trail.sort(key=lambda record: record["sequence"])
    assert [(record["type"], record["actor"].split(":")[0]) for record in trail] == [
        ("forge.repo.registered", "os"),
        ("forge.assignment.created", "os"),
        ("forge.assignment.approved", "os"),
    ]
    assert "ZQX" not in json.dumps(trail) and str(checkout) not in json.dumps(trail)
    assert digest not in json.dumps(trail)
    assert "OK:" in vanthor.ok("audit", "verify")

    # Slice 1 acts on nothing: no task, no run, and the checkout is as it was.
    assert vanthor.shown("agents", "tasks")["tasks"] == []
    done = vanthor.shown("agents", "run-due", "--quiet")
    assert done["tasks"] == []
    assert _files(checkout) == before


# ================================================================ read from the source
def _sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SRC.rglob("*.py"))
    }


def _imports(text: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _statements() -> dict[str, str]:
    return {
        name: " ".join(value.split())
        for name, value in vars(sqlite_forge).items()
        if name.startswith("_SQL_") and not name.endswith("_COLUMNS")
    }


def test_the_forge_package_imports_little_and_only_the_cli_imports_it():
    """ADR-0022, decision 17: beside ``agents/``. It does not import the
    runtime, the tools' registry, the policy, the queue, the store or the
    settings. Slice 2 added four modules, and each has its own short list:
    only the module that builds the tools imports anything of ``tools``."""
    core = {"vanthor.core.errors", "vanthor.memory.forge"}
    allowed = {
        "__init__.py": {"vanthor.forge.checkout"},
        "checkout.py": core,
        "files.py": {"vanthor.memory.forge"},
        "diff.py": set(),
        "changeset.py": {"vanthor.forge.diff", "vanthor.forge.files", "vanthor.memory.forge"},
        # Slice 5: the GitHub client. The types and an error, nothing else:
        # no store, no tool, no settings, and nothing of the other modules.
        "github.py": core,
        # Slice 6. The text of a CI failure: the client's type of a failed
        # job and the types, nothing that reaches anything. And the one
        # module that reads a log from GitHub's log storage, which takes
        # two helpers of the client and never its token.
        "ci.py": {"vanthor.forge.github", "vanthor.memory.forge"},
        "github_logs.py": {"vanthor.forge.github"},
        "tools.py": {
            *core,
            "vanthor.forge",
            "vanthor.forge.files",
            "vanthor.memory.proposals",
            "vanthor.tools.base",
        },
    }
    files = sorted((SRC / "forge").rglob("*.py"))
    assert [path.name for path in files] == sorted(allowed)
    for path in files:
        ours = {
            name
            for name in _imports(path.read_text(encoding="utf-8"))
            if name.startswith("vanthor") and name.rsplit(".", 1)[0] not in allowed[path.name]
        }
        assert ours <= allowed[path.name], (path.name, sorted(ours - allowed[path.name]))
    for relative, text in _sources().items():
        if relative.split("/")[0] in {"cli", "forge"}:
            continue
        assert not any(name.startswith("vanthor.forge") for name in _imports(text)), relative


def test_only_the_forge_command_reaches_the_store_that_approves():
    importers = {
        relative
        for relative, text in _sources().items()
        if any(name.startswith("vanthor.memory.sqlite_forge") for name in _imports(text))
    }
    # Slice 3 added one: the module the worker calls for a task it claimed.
    assert importers == {"cli/forge.py", "cli/forge_run.py"}
    openers = {relative for relative, text in _sources().items() if "SQLiteForgeStore(" in text}
    assert openers == {"cli/forge.py", "cli/forge_run.py"}
    # And the forge command is reached from the command line's entry only.
    users = {
        relative for relative, text in _sources().items() if "vanthor.cli.forge" in _imports(text)
    }
    assert users == {"cli/main.py"}
    # The module of slice 3 is reached by the worker, and by the forge
    # command for the words of the switch. It approves, cancels, creates
    # and registers nothing: only a person's command does.
    runners = {
        relative
        for relative, text in _sources().items()
        if any(name.startswith("vanthor.cli.forge_run") for name in _imports(text))
    }
    assert runners == {"cli/forge.py", "cli/worker.py"}
    run_source = _sources()["cli/forge_run.py"]
    for call in (
        ".approve(",
        ".approve_plan(",
        ".cancel(",
        ".create_assignment(",
        ".register_repo(",
        ".remove_repo(",
        ".record_export(",
        "insert_task",
        "enqueue",
    ):
        assert call not in run_source, call
    # The worker, the runtime, the tools, the delegate tool and the context
    # builder do not know that assignments exist. (The worker calls
    # ``cli/forge_run.py`` and names nothing else of Forge: no store, no
    # table, no type.)
    for relative, text in _sources().items():
        package = relative.split("/")[0]
        if package in {
            "runtime",
            "tools",
            "agents",
            "context",
            "gateway",
            "plugins",
            "security",
        } or (relative in {"cli/worker.py", "cli/agents.py", "cli/proposals.py"}):
            assert re.search(_FORGE_NAMES, text) is None, relative


def test_no_tool_and_no_run_has_anything_of_forge():
    names = set(builtin_registry().names())
    assert not any("forge" in name or name.startswith("repo_") for name in names), names
    parser = build_parser()
    run = next(
        action.choices["run"]
        for action in parser._actions
        if isinstance(getattr(action, "choices", None), dict) and "run" in action.choices
    )
    options = {option for action in run._actions for option in action.option_strings}
    assert not any("forge" in option or "assign" in option for option in options)
    # Slice 2 built the file tools. One module of forge/ imports anything
    # of the tools, and only what a tool is made of: never the registry.
    for path in (SRC / "forge").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        named = {name for name in _imports(text) if name.startswith("vanthor.tools")}
        if path.name == "tools.py":
            assert named == {
                "vanthor.tools.base",
                "vanthor.tools.base.RiskLevel",
                "vanthor.tools.base.Tool",
                "vanthor.tools.base.ToolContext",
            }
        else:
            assert named == set(), path.name
    # Slice 3: exactly one module of src/ imports the module that builds
    # them and calls the function that does, once, for a task the store
    # says is a stage's, and after it asked the switch (decision 7 is the
    # founder's: it is off unless they set it). No command and no run of
    # `vanthor run` does.
    for relative, text in _sources().items():
        named = any(name.startswith("vanthor.forge.tools") for name in _imports(text))
        assert named == (relative == "cli/forge_run.py"), relative
        if relative not in {"forge/tools.py", "cli/forge_run.py"}:
            assert "file_tools" not in text, relative
    builder = _sources()["cli/forge_run.py"]
    assert builder.count("file_tools(") == 1
    prepare = builder[builder.index("def prepare(") : builder.index("def settle_stages(")]
    steps = [
        prepare.index("store.stage_of_task(scope, task.id)"),
        prepare.index("if not settings.forge_runs:"),
        prepare.index("assignment.status != stage"),
        prepare.index("TOOL_NAMES & set(registry.names())"),
        prepare.index("store.check_base("),
        prepare.index("file_tools("),
        prepare.index("registry.register(tool)"),
    ]
    assert steps == sorted(steps)
    # The switch is a setting that is off unless it is set.
    from vanthor.config.settings import Settings

    assert Settings().forge_runs is False
    assert Settings.model_fields["forge_runs"].default is False


def test_approving_needs_a_question_or_the_hash_and_binds_the_write_to_what_was_shown():
    source = (SRC / "cli" / "forge.py").read_text(encoding="utf-8")
    approve = source[source.index("def _approve(") : source.index("def _cancel(")]
    # The order: the hash is demanded and compared, then the sheet is
    # printed, then the question, and only then is a writing store opened.
    steps = [
        approve.index("--yes needs --sha256"),
        approve.index("typed != shown"),
        approve.index("_print_assignment(assignment, err)"),
        approve.index("_confirmed("),
        approve.index("open_store(path)"),
        approve.index("read_checked_out(root)", approve.index("_confirmed(")),
        approve.index("store.approve("),
    ]
    assert steps == sorted(steps)
    assert approve.count("open_store(") == 1
    # What the store is told was shown is worked out from the printed text.
    assert "shown = requirement_hash(assignment.requirement)" in approve
    assert "expected_hash=shown" in approve
    # And so are the agents: the ones whose tools were printed.
    assert "shown_agents = {agent.id: agent.revision for _role, agent in agents}" in approve
    assert "expected_agent_revisions=shown_agents" in approve
    assert approve.index("shown_agents = ") < approve.index("_print_assignment(assignment, err)")
    # The store takes no default for what was shown.
    parameters = inspect.signature(sqlite_forge.SQLiteForgeStore.approve).parameters
    for name in (
        "expected_hash",
        "expected_repo_revision",
        "expected_agent_revisions",
        "base_commit",
        "actor",
        "confirmation",
    ):
        assert parameters[name].default is inspect.Parameter.empty, name
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY, name
    # No option approves several, and none approves by a name other than an ID.
    parser = build_parser()
    args = parser.parse_args(["forge", "assign", "approve", "fa_000000000000"])
    assert args.yes is False and args.sha256 is None
    assert {key for key in vars(args) if key not in {"command", "forge_group", "forge_action"}} >= {
        "assignment",
        "yes",
        "sha256",
    }


def test_the_statements_are_constants_that_name_the_scope_and_delete_nothing():
    statements = _statements()
    assert len(statements) >= 15
    for name, sql in statements.items():
        assert "{" not in sql and "%s" not in sql, name
        assert not sql.startswith(("DELETE", "DROP", "ALTER", "REPLACE")), name
        if name == "_SQL_TABLE_EXISTS":
            continue
        if name == "_SQL_HOLDERS":
            # The one statement that looks across workspaces, on purpose: a
            # directory is one directory whoever registered it. It only
            # reads, and it says of each row whether it is the asker's.
            assert sql.startswith("SELECT CAST(id AS BLOB), CAST(checkout AS BLOB), ")
            assert "(user_id = ? AND workspace_id = ?) FROM forge_assignments WHERE" in sql
            continue
        if sql.startswith("INSERT"):
            assert "(user_id, workspace_id, " in sql, name
        else:
            assert "WHERE user_id = ? AND workspace_id = ?" in sql, name
    # No statement hands a column of text to the driver to decode: a cell
    # whose bytes are not text would fail the whole statement, and with it
    # a list, or a removal by name.
    for name, sql in statements.items():
        if name == "_SQL_TABLE_EXISTS" or not sql.startswith("SELECT"):
            continue
        selected = sql[len("SELECT ") : sql.index(" FROM ")]
        for column in re.split(r", (?![^(]*\))", selected):
            assert column.startswith(("CAST(", "COUNT(", "COALESCE(MAX(seq)", "(user_id = ?")), (
                name,
                column,
            )
            if column.startswith("CAST("):
                assert column.endswith(" AS BLOB)"), (name, column)
    # Every execute is handed one of them, by name.
    tree = ast.parse((SRC / "memory" / "sqlite_forge.py").read_text(encoding="utf-8"))
    executed = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"execute", "executemany", "executescript"}
    ]
    assert len(executed) >= 15
    for call in executed:
        assert call.func.attr == "execute"  # type: ignore[attr-defined]
        first = call.args[0]
        assert isinstance(first, ast.Name) and first.id.startswith("_SQL_"), ast.dump(first)
    # No other module has a statement about these tables.
    for relative, text in _sources().items():
        if relative in {"memory/sqlite_forge.py", "memory/sqlite.py"}:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                flat = " ".join(node.value.split()).upper()
                if re.match(r"(SELECT|INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b", flat):
                    assert "FORGE_" not in flat, relative


def test_a_requirement_is_written_once_and_no_statement_changes_it():
    statements = _statements()
    writes = {name: sql for name, sql in statements.items() if not sql.startswith("SELECT")}
    naming = {name for name, sql in writes.items() if "requirement" in sql}
    assert naming == {"_SQL_INSERT_ASSIGNMENT"}
    insert = writes["_SQL_INSERT_ASSIGNMENT"]
    # It always writes a draft: no caller chooses the state a row starts in.
    assert "'draft'" in insert and "approval" not in insert and "checkout" not in insert
    for name, sql in writes.items():
        if not sql.startswith("UPDATE forge_assignments"):
            continue
        assigned = sql[sql.index(" SET ") : sql.index(" WHERE ")]
        for column in ("requirement", "title", "repo ", "config", "created", "id ", "seq"):
            assert column not in assigned, (name, column)
        # And no statement is handed a state: each names the one it sets.
        assert "status = ?" not in sql, name


def test_one_statement_approves_and_it_names_the_state_it_leaves():
    statements = _statements()
    approving = {name for name, sql in statements.items() if "'approved'" in sql}
    assert approving == {"_SQL_APPROVE"}
    sql = statements["_SQL_APPROVE"]
    assert sql.endswith("AND id = ? AND status = 'draft'")
    # It is executed in one place, inside the step whose failure is recorded.
    source = inspect.getsource(sqlite_forge)
    assert source.count("_SQL_APPROVE,") == 1
    approve = inspect.getsource(sqlite_forge.SQLiteForgeStore._approve)
    assert "_SQL_APPROVE" in approve
    # What is compared under the write lock, before the statement.
    for check in (
        "actual != assignment.requirement_sha256",
        "expected_hash != actual",
        "repo.revision != expected_repo_revision",
        'found.status != "enabled"',
        "found.revision != expected_agent_revisions.get(agent)",
        "_SQL_HOLDERS",
        "paths_overlap(repo.path, ",
    ):
        assert check in approve and approve.index(check) < approve.index("_SQL_APPROVE,"), check
    outer = inspect.getsource(sqlite_forge.SQLiteForgeStore.approve)
    assert "self._database.step(connection)" in outer and "_record_refusal(" in outer
    # Cancelling leaves any state, and nothing leads back out of cancelled.
    assert statements["_SQL_CANCEL"].endswith("AND status != 'cancelled'")
    assert TRANSITIONS["cancelled"] == frozenset()
    assert (
        sum("'cancelled'" in sql and sql.startswith("UPDATE") for sql in statements.values()) == 1
    )


def test_who_holds_a_checkout_is_said_the_same_way_three_times():
    """The states of ``FREE_OF_CHECKOUT``, the store's own check and the
    unique index of migration 15 must agree: a state one of them forgets is
    a second agent in a directory."""
    clause = "status NOT IN (" + ", ".join(f"'{state}'" for state in ("draft", "cancelled")) + ")"
    assert set(FREE_OF_CHECKOUT) == {"draft", "cancelled"}
    assert _statements()["_SQL_HOLDERS"].endswith(f"WHERE checkout != '' AND {clause}")
    migration = next(migration for migration in MIGRATIONS if migration.version == 15)
    index = next(
        " ".join(statement.split())
        for statement in migration.statements
        if "forge_one_assignment_per_checkout" in statement
    )
    assert index.startswith("CREATE UNIQUE INDEX") and index.endswith(f"WHERE {clause}")
    # The one place a statement about forge is not scoped, and it is an index.
    assert "user_id" not in index


def test_the_checkout_reader_only_reads_and_starts_nothing():
    """VANTHOR never runs git and never writes under ``.git``. This is the
    pin of the reader of ``.git``. The modules slice 2 added, which read and
    write files of the checkout itself, are pinned in
    ``tests/security/test_forge_paths.py``."""
    for path in (SRC / "forge" / "__init__.py", SRC / "forge" / "checkout.py"):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        imported = {name.split(".")[0] for name in _imports(text)}
        assert imported <= {
            "__future__",
            "os",
            "re",
            "stat",
            "dataclasses",
            "pathlib",
            "vanthor",
        }, (
            path.name,
            sorted(imported),
        )
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            assert called not in {
                "write_text", "write_bytes", "unlink", "mkdir", "rmdir", "rename", "replace",
                "touch", "chmod", "symlink_to", "hardlink_to", "remove", "makedirs", "rmtree",
                "system", "popen", "Popen", "run", "call", "check_output", "startfile",
                "read_text", "read_bytes", "iterdir", "glob", "rglob", "walk", "scandir", "listdir",
            }, (path.name, called)  # fmt: skip
            if called == "open":
                # One way to open: the flags below, and nothing else.
                assert ast.unparse(node) == "os.open(path, _READ_ONLY)", path.name
    source = inspect.getsource(forge_checkout)
    assert source.count("open(") == 1
    # For reading, without following a link and without waiting. No flag
    # that creates, writes, appends or cuts a file is named anywhere.
    assert set(re.findall(r"\bO_[A-Z]+", source)) == {
        "O_RDONLY",
        "O_NOFOLLOW",
        "O_NONBLOCK",
        "O_CLOEXEC",
        "O_BINARY",
    }
    assert forge_checkout._READ_ONLY & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC) == 0
    for flag in ("O_NOFOLLOW", "O_NONBLOCK"):
        assert forge_checkout._READ_ONLY & getattr(os, flag, 0) == getattr(os, flag, 0)
    # What was opened is looked at before it is read.
    reading = inspect.getsource(forge_checkout._read)
    assert reading.index("os.open(") < reading.index("stat.S_ISREG(os.fstat(descriptor)")
    assert reading.index("stat.S_ISREG(os.fstat(descriptor)") < reading.index("os.read(")
    # The only things read are files with fixed names, and one ref.
    assert set(re.findall(r'_read\(\w+, \("([^"]+)",\)', source)) == {
        ".git",
        "HEAD",
        "commondir",
        "packed-refs",
    }
    assert source.count("_read(") == 6 and "tuple(ref.split" in source
    # Nothing it read is put into an error message.
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            for value in ast.walk(node.exc):
                if isinstance(value, ast.FormattedValue):
                    name = ast.unparse(value.value)
                    assert name in {"what", "root", "path", "branch"}, name


def test_the_forge_command_never_prints_a_hash_without_the_text():
    source = (SRC / "cli" / "forge.py").read_text(encoding="utf-8")
    assert source.count("with_hash=True") == 1
    # Slice 3 prints a second text with a hash that approves, the plan:
    # through the same function, so the one place below is still the only
    # one that prints a hash, and it prints the text with it.
    assert source.count("_print_text(") == 3  # its definition, a requirement, a plan
    show = source[source.index("def _show(") : source.index("def _list(")]
    assert "with_hash=True" in show
    # The printing that shows the hash is the one that prints the text.
    printing = source[source.index("def _print_assignment(") : source.index("def _show(")]
    assert "sha256:" in printing
    # Every row of the text is printed behind one of the two gutters, and
    # the rows are the command's own (broken at a fixed width).
    assert "print((MORE_GUTTER if index else TEXT_GUTTER) + row, file=out)" in printing
    assert "for index, row in enumerate(_rows(line))" in printing
    assert 'terminal_safe(line, keep="\\t")' in inspect.getsource(forge_cli._rows)
    assert len(forge_cli.TEXT_GUTTER) == len(forge_cli.MORE_GUTTER) == 4
    assert forge_cli.TEXT_GUTTER != forge_cli.MORE_GUTTER
    assert len(forge_cli.TEXT_GUTTER) + forge_cli.TEXT_COLUMNS < 80
    assert "secrets.token_hex(_TEXT_TOKEN_BYTES)" in printing
    # Slice 6 prints one more hash that approves, of what CI reported: in
    # `forge fix`, with the text it is of, before the question. (`forge
    # show` prints that hash beside the same text, as part of the view.)
    assert len(re.findall(r'f"  sha256:\s+\{', source)) == 2
    fix = source[source.index("def _fix(") :]
    assert fix.count('f"  sha256:') == 1
    assert fix.index('f"  sha256:') < fix.index('"CI FAILURE",') < fix.index("_confirmed(")
