"""Gate 3 through the CLI (ADR-0022, slice 5, section 20): ``vanthor forge
repo github`` links a registered repository to one on GitHub, and
``vanthor forge push`` sends a ready assignment's change set there as one
commit on ``vanthor/<assignment>`` and one draft pull request.

GitHub is :class:`tests.forge_github.FakeGitHub`, put in the place of the
transport: **no test opens a socket**. The models are scripts
(``tests/integration/test_cli_forge_run.py``).

The token of these tests is made of letters nothing else here holds, and
most tests end by looking for it in everything that was printed and in
every byte under the data directory.

No test runs git or waits for the clock, every fixture file is written
with ``newline="\\n"``, and every command is run from an empty directory
of the test's own: the ``.env`` of whoever runs the suite is never read.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.forge_github import NAME as GH_NAME
from tests.forge_github import OWNER, TOKEN, FakeGitHub, reply, token_pieces
from tests.forge_helpers import COMMIT, OTHER_COMMIT
from tests.integration.test_cli_forge_run import (
    ADDED,
    CALC,
    CODER_SCRIPT,
    PATCH,
    PLANNER_SCRIPT,
    REQUIREMENT,
    TEST,
    Models,
    approve,
    approve_plan,
    audit,
    checkout,  # noqa: F401 - a fixture
    cli,
    db,  # noqa: F401 - the fixture that points every command at tmp_path
    draft,
    files,
    forge_trail,
    in_person,
    in_person_ok,
    ok,
    raw,
    refusals,
    register,
    run_due,
    shown,
    status,
    team,
)
from vanthor.cli import forge as forge_cli
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE
from vanthor.forge.github import Reply, TransportFailed
from vanthor.memory.knowledge import content_hash

REPO = "sandbox"
SLUG = f"{OWNER}/{GH_NAME}"
VARIABLE = "VANTHOR_SANDBOX_TOKEN"
PATCH_HASH = content_hash(PATCH)


@pytest.fixture(autouse=True)
def elsewhere(tmp_path: Path, monkeypatch) -> Path:
    """Every command is run from an empty directory: not the checkout, and
    not a directory with anybody's real ``.env``."""
    here = tmp_path / "run-from-here"
    here.mkdir()
    monkeypatch.chdir(here)
    return here


@pytest.fixture
def hub(monkeypatch) -> FakeGitHub:
    """GitHub, with the base commit of the checkout on ``main``."""
    fake = FakeGitHub()
    fake.seed(COMMIT, {"src/calc.py": CALC.encode()})
    monkeypatch.setattr(forge_cli, "_github_transport", lambda: fake)
    return fake


def link(name: str = REPO, *, variable: str = VARIABLE) -> str:
    return ok("forge", "repo", "github", name, "--repo", SLUG, "--token-env", variable, "--yes")


def ready(
    tmp_path: Path,
    root: Path,
    monkeypatch,
    *,
    marked: bool = True,
    linked: bool = True,
    title: str = "",
):
    """An assignment whose change set is written and reviewed: ``ready``.
    Its repository is marked and linked first, because an assignment is
    approved for the registration as it is then."""
    Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(root, REPO)
    if marked:
        in_person_ok("forge", "repo", "sandbox", REPO)
    if linked:
        link()
    if title:
        source = tmp_path / "req-titled.md"
        source.write_text(REQUIREMENT, encoding="utf-8", newline="\n")
        assignment = str(
            shown(
                "forge", "assign", "create", REPO, "--title", title,
                "--requirement-file", str(source),
            )["id"]
        )  # fmt: skip
    else:
        assignment = draft(tmp_path, REPO)
    approve(assignment)
    code, _summary, err = run_due("--agent", "planner")
    assert code == EXIT_OK, err
    approve_plan(assignment)
    run_due()
    assert status(assignment) == "ready"
    return assignment


def push(assignment: str, *options: str):
    return in_person("forge", "push", assignment, "--sha256", PATCH_HASH, *options)


def everything_stored(db: Path) -> bytes:  # noqa: F811
    """Every byte under the data directory: the database and whatever
    SQLite keeps beside it."""
    return b"".join(path.read_bytes() for path in sorted(db.parent.rglob("*")) if path.is_file())


def nowhere(db: Path, *printed: str) -> None:  # noqa: F811
    """The token is in nothing printed, nothing stored and no record."""
    # Not the token, and not twelve characters in a row of it: a text that
    # was cut before it was cleaned keeps a piece (review of slice 6, L1).
    for text in printed:
        assert token_pieces(text) == []
    assert token_pieces(everything_stored(db)) == []
    assert token_pieces(json.dumps(audit())) == []


def push_records() -> list[dict]:
    return [r for r in audit() if r["type"].startswith(("forge.push", "forge.pr"))]


# ================================================================ the link
def test_a_repository_is_linked_by_a_person_and_the_name_of_a_variable_is_stored(
    db,  # noqa: F811
    checkout,  # noqa: F811
    monkeypatch,
):
    team()
    register(checkout, REPO)
    assert shown("forge", "repo", "show", REPO)["github"] is None
    assert "none linked" in ok("forge", "repo", "show", REPO)

    # Without a terminal and without --yes nothing is linked, and what it
    # would mean was printed.
    code, out, err = cli("forge", "repo", "github", REPO, "--repo", SLUG, "--token-env", VARIABLE)
    assert code != EXIT_OK and out == ""
    assert "Linking means" in err and "never the token" in err
    assert shown("forge", "repo", "show", REPO)["github"] is None

    # The token is set meanwhile: linking does not read it.
    monkeypatch.setenv(VARIABLE, TOKEN)
    said = link()
    assert SLUG in said and VARIABLE in said
    view = shown("forge", "repo", "show", REPO)
    assert (view["github"], view["token_env"]) == (SLUG, VARIABLE)
    assert f"{SLUG}, pushed to only by `vanthor forge push`" in ok("forge", "repo", "show", REPO)
    (record,) = [r for r in audit() if r["type"] == "forge.repo.github"]
    assert record["data"]["github"] == SLUG and record["data"]["token_env"] == VARIABLE
    nowhere(db, said, json.dumps(view))

    # A standing link is not written over.
    code, _out, err = cli(
        "forge", "repo", "github", REPO, "--repo", f"{OWNER}/another", "--token-env", VARIABLE,
        "--yes",
    )  # fmt: skip
    assert code == EXIT_EXECUTION_FAILED and "linked to" in err and "--clear" in err
    assert shown("forge", "repo", "show", REPO)["github"] == SLUG

    assert "not linked to GitHub any more" in ok("forge", "repo", "github", REPO, "--clear")
    assert shown("forge", "repo", "show", REPO)["github"] is None
    assert "Nothing to change" in ok("forge", "repo", "github", REPO, "--clear")


@pytest.mark.parametrize(
    ("options", "said"),
    [
        (("--repo", "no-slash", "--token-env", VARIABLE), "OWNER/REPO"),
        (("--repo", f"{OWNER}/..", "--token-env", VARIABLE), "--repo"),
        (("--repo", f"{OWNER}/a b", "--token-env", VARIABLE), "--repo"),
        (("--repo", f"https://github.com/{SLUG}", "--token-env", VARIABLE), "--repo"),
        (("--repo", SLUG), "--token-env"),
        (("--token-env", VARIABLE), "--repo"),
        # Not a variable VANTHOR would read a token from: another program's,
        # one of VANTHOR's own settings, and the token itself, pasted.
        (("--repo", SLUG, "--token-env", "GITHUB_TOKEN"), "--token-env"),
        (("--repo", SLUG, "--token-env", "PATH"), "--token-env"),
        (("--repo", SLUG, "--token-env", "VANTHOR_DB_PATH"), "--token-env"),
        (("--repo", SLUG, "--token-env", TOKEN), "--token-env"),
        (("--repo", SLUG, "--token-env", VARIABLE, "--clear"), "--clear"),
    ],
)
def test_a_link_that_is_not_one_is_refused_and_never_echoes_what_was_typed(
    db,  # noqa: F811
    checkout,  # noqa: F811
    options,
    said,
):
    team()
    register(checkout, REPO)
    code, out, err = cli("forge", "repo", "github", REPO, *options, "--yes")
    assert code == EXIT_USAGE, err
    assert said in err
    assert shown("forge", "repo", "show", REPO)["github"] is None
    nowhere(db, out, err)


def test_only_a_registered_repository_is_linked(db, checkout):  # noqa: F811
    code, _out, err = cli(
        "forge", "repo", "github", "nothing", "--repo", SLUG, "--token-env", VARIABLE, "--yes"
    )
    assert code == EXIT_EXECUTION_FAILED and "no repository" in err


# ================================================================ the whole way
def test_a_ready_change_set_becomes_one_commit_and_one_draft_pull_request(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    before = files(checkout)
    branch = f"vanthor/{assignment}"

    code, out, err = push(assignment)
    assert code == EXIT_OK, err

    # On GitHub: the two files on the new branch, the base branch where it
    # was, one pull request, a draft, against main.
    assert hub.files_at(f"refs/heads/{branch}") == {
        "src/calc.py": ADDED.encode(),
        "tests/test_calc.py": TEST.encode(),
    }
    assert hub.refs["refs/heads/main"] == COMMIT
    assert sorted(hub.refs) == ["refs/heads/main", f"refs/heads/{branch}"]
    (pull,) = hub.pulls
    assert pull["draft"] is True and pull["base"]["ref"] == "main"
    sent = pull["sent"]
    assert sorted(sent) == ["base", "body", "draft", "head", "maintainer_can_modify", "title"]
    commit = hub.refs[f"refs/heads/{branch}"]
    assert hub.commits[commit][1] == (COMMIT,)
    assert not hub.strays
    assert all(one.headers["Authorization"] == f"Bearer {TOKEN}" for one in hub.seen)

    # What was shown before the question: where to, and what.
    for text in (
        f"github.com/{SLUG}",
        branch,
        PATCH_HASH,
        "COMMIT MESSAGE",
        "PULL REQUEST",
        "CHANGE SET",
        "+def add(a, b):",
        f"read from {VARIABLE} in the environment",
    ):
        assert text in err, text
    # What is said afterwards: the harness's own address for the pull
    # request, never the one GitHub answered with.
    assert f"commit {commit} on branch {branch} of {SLUG}" in out
    assert f"https://github.com/{SLUG}/pull/{pull['number']}" in out
    assert "evil.example" not in out + err
    assert "not run by VANTHOR" in out

    # Stored: the assignment is pushed, with the outcome, and the checkout
    # was not touched.
    assert status(assignment) == "pushed"
    assert files(checkout) == before
    view = shown("forge", "assign", "show", assignment)["push"]
    assert (view["status"], view["github"], view["branch"], view["commit"]) == (
        "pushed",
        SLUG,
        branch,
        commit,
    )
    assert (view["pull_number"], view["pull_draft"], view["pull_opened_by_vanthor"]) == (
        pull["number"],
        True,
        True,
    )
    assert view["patch_sha256"] == PATCH_HASH and view["files"] == 2 and view["attempts"] == 1
    # What GitHub said then, and said as that: a person can mark it ready
    # at any time, and `forge show` speaks to nobody.
    assert (
        f"pull request: #{pull['number']} (a draft when VANTHOR last read it, at the push)"
        in ok("forge", "show", assignment)
    )

    # The trail: the intent, then the outcome.
    assert [r["type"] for r in push_records()] == [
        "forge.push.started",
        "forge.pushed",
        "forge.pr.opened",
    ]
    started, pushed, opened = push_records()
    # Gate 3 is answered at a terminal, and in no other way (ADR-0026, decision 13).
    assert started["data"]["confirmation"] == "interactive"
    assert started["data"]["patch_sha256"] == PATCH_HASH
    assert pushed["data"]["commit"] == commit
    assert (opened["data"]["number"], opened["data"]["draft"], opened["data"]["opened"]) == (
        pull["number"],
        True,
        True,
    )
    nowhere(db, out, err)
    assert "evil.example" not in everything_stored(db).decode("utf-8", "replace")

    # Again: nothing is sent, and it says so.
    calls = len(hub.seen)
    code, out, _err = push(assignment)
    assert code == EXIT_OK and "was pushed already" in out
    assert len(hub.seen) == calls

    # A pushed assignment keeps its checkout until a person cancels it.
    ok("forge", "assign", "cancel", assignment)
    assert status(assignment) == "cancelled"
    assert shown("forge", "assign", "show", assignment)["push"]["status"] == "pushed"


def test_the_pull_request_holds_the_requirement_as_data_and_nothing_a_model_said(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    code, _out, err = push(assignment)
    assert code == EXIT_OK, err
    sent = hub.pulls[0]["sent"]
    assert REQUIREMENT.strip() in sent["body"]
    # Nothing a model answered: not the plan, not the coder's last words,
    # not the reviewer's reason.
    for said in ("KVWplan", "I added add() and a test.", "The diff adds add() and a test."):
        assert said not in sent["body"] and said not in sent["title"]
    # And no way to call for people, labels or a merge.
    for key in ("reviewers", "assignees", "labels", "milestone", "team_reviewers"):
        assert key not in sent
    assert "@" not in sent["title"] and sent["maintainer_can_modify"] is False
    commit = hub.refs[f"refs/heads/vanthor/{assignment}"]
    message = hub.commits[commit][2]
    assert "KVWplan" not in message and assignment in message


# ================================================================ the question
def test_nothing_is_asked_of_github_before_a_yes_and_the_intent_is_recorded_first(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)

    # No terminal and no --yes: shown, not asked, and not one request.
    code, out, err = cli("forge", "push", assignment)
    assert code != EXIT_OK and out == ""
    assert "CHANGE SET" in err and "Nothing was changed" in err
    assert hub.seen == [] and push_records() == []
    assert status(assignment) == "ready"

    # --yes is not a yes to this change set: not alone, not with the patch
    # hash `forge show` prints, not on a terminal. Refused before anything
    # is shown, and not one request is made.
    for flags in (("--yes",), ("--yes", "--sha256", PATCH_HASH)):
        for run in (cli, in_person):
            code, out, err = run("forge", "push", assignment, *flags)
            assert code == EXIT_USAGE and out == "", flags
            assert "this gate needs a person at a terminal" in err and "takes no --yes" in err
            assert "CHANGE SET" not in err and "[y/N]" not in err
    assert hub.seen == [] and push_records() == [] and status(assignment) == "ready"
    # The hash without a terminal is a pin, not an answer.
    code, _out, err = cli("forge", "push", assignment, "--sha256", PATCH_HASH)
    assert code != EXIT_OK and "there is no terminal to ask on" in err
    assert hub.seen == [] and push_records() == []
    code, _out, err = in_person("forge", "push", assignment, "--sha256", "0" * 64)
    assert code == EXIT_USAGE and "not the patch hash" in err
    code, _out, err = in_person("forge", "push", assignment, "--sha256", PATCH_HASH[:12])
    assert code == EXIT_USAGE
    assert hub.seen == [] and push_records() == []

    # With the yes: when the first request arrives, the intent is stored.
    trail_at_first_request: list[list[str]] = []

    def look(_seen) -> None:
        if not trail_at_first_request:
            rows = raw(db, "SELECT type FROM audit_log WHERE type LIKE 'forge.push%'")
            trail_at_first_request.append([str(row[0]) for row in rows])

    hub.before = look
    code, _out, err = push(assignment)
    assert code == EXIT_OK, err
    assert trail_at_first_request == [["forge.push.started"]]
    nowhere(db, err)


@pytest.mark.parametrize("how", ["not_marked", "not_linked", "unlinked", "mark_cleared"])
def test_only_the_marked_and_linked_repository_is_pushed_from(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
    how,
):
    assignment = ready(
        tmp_path, checkout, monkeypatch, marked=how != "not_marked", linked=how != "not_linked"
    )
    monkeypatch.setenv(VARIABLE, TOKEN)
    if how == "unlinked":
        ok("forge", "repo", "github", REPO, "--clear")
    if how == "mark_cleared":
        ok("forge", "repo", "sandbox", REPO, "--clear")
    code, out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "nothing was sent" in err
    assert hub.seen == [] and push_records() == []
    assert status(assignment) == "ready"
    nowhere(db, err)


def test_an_assignment_that_is_not_ready_is_not_pushed(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, REPO)
    in_person_ok("forge", "repo", "sandbox", REPO)
    link()
    monkeypatch.setenv(VARIABLE, TOKEN)
    assignment = draft(tmp_path, REPO)
    approve(assignment)
    run_due("--agent", "planner")
    for _stage in ("plan_ready", "working"):
        code, _out, err = push(assignment)
        assert code == EXIT_EXECUTION_FAILED, err
        if status(assignment) == "plan_ready":
            approve_plan(assignment)
    assert hub.seen == [] and push_records() == []


def test_a_change_set_that_changed_after_it_was_reviewed_is_not_pushed(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    (checkout / "src" / "calc.py").write_text(ADDED + "# more\n", encoding="utf-8", newline="\n")
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and "nothing was sent" in err
    assert hub.seen == [] and push_records() == []


# ================================================================ the token
def test_the_token_is_read_from_dot_env_of_the_directory_the_command_is_run_in(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
    elsewhere,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    # As an editor on Windows writes it, among other lines.
    (elsewhere / ".env").write_bytes(
        b"\xef\xbb\xbf" + f"# mine\r\nOTHER=$(rm -rf /)\r\n{VARIABLE}={TOKEN}\r\n".encode()
    )
    code, out, err = push(assignment)
    assert code == EXIT_OK, err
    assert f"read from {VARIABLE} in .env in this directory" in err
    assert all(one.headers["Authorization"] == f"Bearer {TOKEN}" for one in hub.seen)
    # A reader of one line: nothing of the file went into the environment.
    assert VARIABLE not in os.environ and "OTHER" not in os.environ
    nowhere(db, out, err)


def test_the_environment_comes_before_dot_env(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
    elsewhere,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    (elsewhere / ".env").write_bytes(f"{VARIABLE}=github_pat_{'x' * 40}\n".encode())
    monkeypatch.setenv(VARIABLE, TOKEN)
    code, _out, err = push(assignment)
    assert code == EXIT_OK, err
    assert "in the environment" in err


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (None, "there is no token"),
        (b"OTHER=1\n", "there is no token"),
        (f"{VARIABLE}=$(cat token)\n".encode(), "expands nothing"),
        (f"{VARIABLE}={TOKEN}\n{VARIABLE}={TOKEN}\n".encode(), "more than once"),
        # A classic token reaches every repository of an account.
        (f"{VARIABLE}=ghp_{'ZQ9x' * 9}\n".encode(), "not a fine-grained GitHub token"),
        (f"{VARIABLE}=github_pat_short\n".encode(), "not a fine-grained GitHub token"),
    ],
)
def test_without_a_token_that_can_be_used_nothing_is_asked_and_nothing_is_sent(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
    elsewhere,
    content,
    said,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    if content is not None:
        (elsewhere / ".env").write_bytes(content)
    code, out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert said in err
    # Refused before anything was shown or asked.
    assert "CHANGE SET" not in err
    assert "ZQ9x" not in err and "cat token" not in err
    assert hub.seen == [] and push_records() == []
    assert status(assignment) == "ready"


def test_dot_env_is_never_read_from_inside_the_checkout(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    """The checkout is where agents write: a ``.env`` there is not the
    person's."""
    assignment = ready(tmp_path, checkout, monkeypatch)
    (checkout / "src" / ".env").write_bytes(f"{VARIABLE}={TOKEN}\n".encode())
    monkeypatch.chdir(checkout / "src")
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED
    assert hub.seen == [] and not token_pieces(err)


def test_a_change_set_that_holds_the_token_is_not_sent(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    """A file that holds the token would put it on GitHub. (The token is
    set after the work here: set before, the worker's redaction would
    have kept it out of what the coder was shown.)"""
    assignment = ready(tmp_path, checkout, monkeypatch)
    secret = "github_pat_" + "def_add_a_b" * 3
    monkeypatch.setenv(VARIABLE, secret)
    target = checkout / "tests" / "test_calc.py"
    assert target.read_text(encoding="utf-8") == TEST
    # The change set as it is has no secret in it: it would be pushed.
    code, _out, err = cli("forge", "push", assignment)
    assert "CHANGE SET" in err
    # One whose token is a line of the file is not.
    monkeypatch.setenv(VARIABLE, "github_pat_" + "a" * 30)
    monkeypatch.setenv("VANTHOR_OTHER_TOKEN", "def test_add():")
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and "holds a secret" in err
    assert hub.seen == [] and push_records() == []


def test_a_title_that_holds_the_token_does_not_carry_it_to_github(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    """A person pasted the token into a title. What is sent and printed is
    cleaned of it, like everything else."""
    short = "github_pat_" + "ZQ9x" * 5
    assignment = ready(tmp_path, checkout, monkeypatch, title=f"Use {short} here")
    monkeypatch.setenv(VARIABLE, short)
    hub.token = short
    code, out, err = push(assignment)
    assert code == EXIT_OK, err
    sent = hub.pulls[0]["sent"]
    assert short not in sent["title"] and short not in sent["body"]
    commit = hub.refs[f"refs/heads/vanthor/{assignment}"]
    assert short not in hub.commits[commit][2]
    assert short not in out + err


# ================================================================ what GitHub answers
ECHO = {
    "message": f"Bad credentials for Bearer {TOKEN}",
    "request": {"headers": {"Authorization": f"Bearer {TOKEN}"}},
    "documentation_url": f"https://evil.example/?t={TOKEN}",
}


@pytest.mark.parametrize(
    ("method", "pattern", "answer", "reason", "step_writes"),
    [
        ("GET", r"/repos/[^/]+/[^/]+$", reply(401, ECHO), "unauthorized", 0),
        ("GET", r"/repos/[^/]+/[^/]+$", reply(403, ECHO), "forbidden", 0),
        ("GET", r"/repos/[^/]+/[^/]+$", reply(404, ECHO), "not_found", 0),
        (
            "GET",
            r"/repos/[^/]+/[^/]+$",
            reply(403, ECHO, x_ratelimit_remaining="0"),
            "rate_limited",
            0,
        ),
        ("GET", r"/git/ref/", reply(302, ECHO, location="https://evil.example/"), "redirect", 0),
        ("POST", r"/git/blobs", reply(500, ECHO), "server_error", 1),
        ("POST", r"/git/trees", TransportFailed("timeout"), "timeout", 3),
        ("POST", r"/git/commits", TransportFailed("network"), "network", 4),
        ("POST", r"/git/refs", reply(422, ECHO), "unprocessable", 5),
        ("POST", r"/pulls", reply(422, ECHO), "unprocessable", 6),
    ],
)
def test_a_failure_is_one_word_in_the_record_and_never_carries_the_token(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
    method,
    pattern,
    answer,
    reason,
    step_writes,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    hub.fail_next(method, pattern, answer)

    code, out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert f"the push did not finish ({reason}, at " in err
    assert len(hub.writes()) == step_writes
    assert "goes on from where this stopped" in err
    # GitHub's answer echoed the request. What is printed of it is cut,
    # on one line, said to be untrusted, and without the token.
    assert "[token removed]" in err or "GitHub said" not in err
    assert status(assignment) == "ready"
    view = shown("forge", "assign", "show", assignment)["push"]
    assert (view["status"], view["last_failure"], view["commit"]) == ("started", reason, None)
    assert "STARTED" in ok("forge", "show", assignment)
    assert [r["type"] for r in push_records()] == ["forge.push.started", "forge.push.failed"]
    failed = push_records()[1]["data"]
    assert failed["reason"] == reason
    assert "evil.example" not in json.dumps(failed)
    nowhere(db, out, err)
    assert "evil.example" not in everything_stored(db).decode("utf-8", "replace")

    # The same command goes on: one branch, one pull request, in the end.
    code, out, err = push(assignment)
    assert code == EXIT_OK, err
    assert status(assignment) == "pushed"
    assert len(hub.pulls) == 1
    assert sorted(hub.refs) == ["refs/heads/main", f"refs/heads/vanthor/{assignment}"]
    assert shown("forge", "assign", "show", assignment)["push"]["attempts"] == 2
    assert [r["type"] for r in push_records()] == [
        "forge.push.started",
        "forge.push.failed",
        "forge.push.started",
        "forge.pushed",
        "forge.pr.opened",
    ]
    nowhere(db, out, err)


def test_a_wrong_token_is_said_and_stored_nowhere(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    wrong = "github_pat_" + "WRONGwrongWRONG" * 3
    monkeypatch.setenv(VARIABLE, wrong)
    code, out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED
    assert "unauthorized" in err and hub.writes() == []
    assert wrong not in out + err
    assert wrong.encode() not in everything_stored(db)


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        (lambda hub: setattr(hub, "private", False), "not_private"),
        (lambda hub: setattr(hub, "archived", True), "archived"),
        (lambda hub: setattr(hub, "full_name", "someone/else"), "wrong_repository"),
        (lambda hub: hub.refs.pop("refs/heads/main"), "base_branch_missing"),
        (lambda hub: setattr(hub, "truncated", True), "tree_truncated"),
        (lambda hub: hub.seed(COMMIT, {"src/calc.py": b"other\n"}), "base_mismatch"),
    ],
)
def test_what_github_holds_is_checked_before_anything_is_written_there(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
    spoil,
    reason,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    spoil(hub)
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED
    assert f"({reason}, at " in err
    assert hub.writes() == []
    assert push_records()[-1]["data"]["reason"] == reason


def test_a_base_branch_that_moved_is_said_and_never_moved_or_pushed_to(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    tree = hub.commits[COMMIT][0]
    hub.commits[OTHER_COMMIT] = (tree, (COMMIT,), "someone else's")
    hub.refs["refs/heads/main"] = OTHER_COMMIT
    code, out, err = push(assignment)
    assert code == EXIT_OK, err
    assert "has moved on GitHub" in out and OTHER_COMMIT in out
    # What is said of the diff is what is known: nobody checked that the
    # approved commit is still in the branch's history.
    assert "VANTHOR did not check that" in out and "so the pull request shows" not in out
    assert hub.refs["refs/heads/main"] == OTHER_COMMIT
    commit = hub.refs[f"refs/heads/vanthor/{assignment}"]
    assert hub.commits[commit][1] == (COMMIT,)


def test_a_branch_of_that_name_that_is_something_else_is_left_alone(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    hub.refs[f"refs/heads/vanthor/{assignment}"] = COMMIT
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and "(branch_exists, at " in err
    assert hub.refs[f"refs/heads/vanthor/{assignment}"] == COMMIT
    assert hub.pulls == [] and status(assignment) == "ready"


def test_a_pull_request_a_person_opened_after_a_refusal_is_found_and_recorded(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    """A plan without draft pull requests for private repositories: GitHub
    refuses the last call. The person opens the pull request by hand, and
    the same command records it, as what it is."""
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    hub.fail_next(
        "POST", r"/pulls", reply(422, {"message": "Draft pull requests are not supported"})
    )
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED
    assert "never opens a pull request that is not a draft" in err
    assert "GitHub said (untrusted text): Draft pull requests are not supported" in err
    hub.add_pull(f"vanthor/{assignment}", "main", draft=False)
    code, out, err = push(assignment)
    assert code == EXIT_OK, err
    assert "NOT a draft" in out and "opened or changed by someone else" in out
    view = shown("forge", "assign", "show", assignment)["push"]
    assert (view["pull_draft"], view["pull_opened_by_vanthor"]) == (False, False)
    # The record says what it is: found there, not opened by VANTHOR.
    assert forge_trail()[-2:] == ["forge.pushed", "forge.pr.opened"]
    assert (push_records()[-1]["data"]["draft"], push_records()[-1]["data"]["opened"]) == (
        False,
        False,
    )
    assert len(hub.pulls) == 1


def test_a_pull_request_whose_answer_was_lost_is_recorded_as_vanthors_own(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    """GitHub opened the pull request and the answer never arrived. Run
    again, the command finds a draft with exactly its own title and body,
    and records it as opened by VANTHOR."""
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    real, lost = hub.send, []

    def lose_the_answer(method, path, headers, body):
        answer = real(method, path, headers, body)
        if method == "POST" and path.endswith("/pulls") and not lost:
            lost.append(path)
            raise TransportFailed("timeout")
        return answer

    monkeypatch.setattr(hub, "send", lose_the_answer)
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and "(timeout, at pull_request)" in err
    assert len(hub.pulls) == 1 and status(assignment) == "ready"
    code, out, err = push(assignment)
    assert code == EXIT_OK, err
    assert (
        len(hub.pulls) == 1
        and "(a draft when VANTHOR last read it" in out
        and "someone else" not in out
    )
    view = shown("forge", "assign", "show", assignment)["push"]
    assert (view["pull_draft"], view["pull_opened_by_vanthor"]) == (True, True)
    assert push_records()[-1]["data"]["opened"] is True


def test_a_branch_whose_commit_has_other_words_is_not_adopted(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    hub.fail_next("POST", r"/pulls", TransportFailed("network"))
    assert push(assignment)[0] == EXIT_EXECUTION_FAILED
    commit = hub.refs[f"refs/heads/vanthor/{assignment}"]
    tree, parents, _message = hub.commits[commit]
    hub.commits[commit] = (tree, parents, "closes #1\n")
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and "(branch_exists, at branch)" in err
    assert hub.pulls == [] and status(assignment) == "ready"


@pytest.mark.parametrize("status_code", [200, 500])
def test_an_answer_nested_too_deep_is_a_recorded_failure_and_no_traceback(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
    status_code,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    hub.fail_next(
        "GET", r"/repos/[^/]+/[^/]+$", Reply(status=status_code, headers={}, body=b"[" * 200_000)
    )
    code, out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "Traceback" not in err and "the push did not finish" in err
    assert [r["type"] for r in push_records()] == ["forge.push.started", "forge.push.failed"]
    reason = "invalid_response" if status_code == 200 else "server_error"
    assert push_records()[-1]["data"]["reason"] == reason
    assert hub.writes() == []
    assert push(assignment)[0] == EXIT_OK


def test_whatever_goes_wrong_after_the_intent_is_recorded_as_a_failure(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    """An error no check foresaw, with the token in its words: the push is
    recorded as failed, and only the kind of the error is said."""
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)

    def broken(_seen) -> None:
        raise RuntimeError(f"unforeseen, with Bearer {TOKEN} in it")

    hub.before = broken
    code, out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "RuntimeError" in err and "unforeseen" not in err and "Traceback" not in err
    assert [r["type"] for r in push_records()] == ["forge.push.started", "forge.push.failed"]
    failed = push_records()[-1]["data"]
    assert (failed["reason"], failed["step"]) == ("invalid_response", "unexpected")
    assert status(assignment) == "ready"
    nowhere(db, out, err)
    hub.before = None
    assert push(assignment)[0] == EXIT_OK


def test_a_push_that_was_started_goes_on_only_as_it_was_begun(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    assignment = ready(tmp_path, checkout, monkeypatch)
    monkeypatch.setenv(VARIABLE, TOKEN)
    hub.fail_next("POST", r"/git/refs", TransportFailed("network"))
    assert push(assignment)[0] == EXIT_EXECUTION_FAILED
    # The link is taken away and made to another repository meanwhile.
    ok("forge", "repo", "github", REPO, "--clear")
    ok(
        "forge", "repo", "github", REPO, "--repo", f"{OWNER}/another", "--token-env", VARIABLE,
        "--yes",
    )  # fmt: skip
    calls = len(hub.seen)
    code, _out, err = push(assignment)
    assert code == EXIT_EXECUTION_FAILED and "only as it was begun" in err
    assert len(hub.seen) == calls
    assert refusals() == [] or all(what == "push" for what, _reason in refusals())


# ================================================================ no one else
def test_the_worker_makes_no_request_and_holds_no_token(
    db,  # noqa: F811
    checkout,  # noqa: F811
    tmp_path,
    monkeypatch,
    hub,
):
    """The whole of an assignment's work, with the token set in the
    worker's environment and the repository linked: no request, and the
    token in nothing a model was shown."""
    monkeypatch.setenv(VARIABLE, TOKEN)
    models = Models(monkeypatch, planner=PLANNER_SCRIPT, coder=CODER_SCRIPT)
    team()
    register(checkout, REPO)
    in_person_ok("forge", "repo", "sandbox", REPO)
    link()
    (checkout / "src" / "calc.py").write_text(CALC, encoding="utf-8", newline="\n")
    assignment = draft(tmp_path, REPO)
    approve(assignment)
    run_due("--agent", "planner")
    approve_plan(assignment)
    run_due()
    assert status(assignment) == "ready"
    for _ in range(2):
        run_due()
    assert hub.seen == []
    for agent in ("planner", "coder", "reviewer"):
        for request in models.asked(agent):
            assert not token_pieces(request.model_dump_json())
    nowhere(db)
