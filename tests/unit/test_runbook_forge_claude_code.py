"""The runbook for Forge driven from Claude Code names only things that exist.

``docs/runbooks/forge-with-claude-code.md`` is followed by a person with a
real key, a real token and a real model, and part of it is pasted into a
coding agent as its instructions. So every ``vanthor`` command in it (in a
PowerShell block, in the prompt for Claude Code, and in the running text) is
parsed by the real parser, every ``VANTHOR_...`` name is a real setting, a
key variable of the example endpoints file or the token variable, and the
prompt keeps the lines that say what the agent must never do.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

from vanthor.cli.main import build_parser
from vanthor.config.settings import Settings, env_name
from vanthor.forge.coder_process import FLAGS, TESTED_VERSIONS, model_problem
from vanthor.gateway.accounting import load_price_table
from vanthor.gateway.openai_compat import endpoint_of, load_endpoints
from vanthor.memory.forge import (
    CODER_PROCESS_PROVIDER,
    MAX_CODER_PROCESS_RUNS_PER_DAY,
    TOKEN_VARIABLE_PATTERN,
)

ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = ROOT / "docs" / "runbooks" / "forge-with-claude-code.md"
TEXT = RUNBOOK.read_text(encoding="utf-8")
FENCE = re.compile(r"```([a-z]*)\n(.*?)```", flags=re.DOTALL)
BLOCKS = [(kind, body) for kind, body in FENCE.findall(TEXT)]
PROSE = FENCE.sub("", TEXT)
PREFIX = "uv run vanthor "


def _lines(*kinds: str) -> list[str]:
    return [
        line.strip()
        for kind, body in BLOCKS
        if kind in kinds
        for line in body.splitlines()
        if line.strip()
    ]


def _commands(lines: list[str]) -> list[str]:
    """What follows ``uv run vanthor`` on a line, also where the line starts
    with words of a sentence (the prompt's "Gate 1 is mine:  uv run ...")."""
    return [line[line.index(PREFIX) + len(PREFIX) :] for line in lines if PREFIX in line]


POWERSHELL = _lines("powershell")
TYPED = _commands(POWERSHELL)
(PROMPT,) = [body for kind, body in BLOCKS if kind == "text" and "HARD RULES" in body]
PROMPTED = _commands([line.strip() for line in PROMPT.splitlines()])
INLINE = [" ".join(found.split()) for found in re.findall(r"`(?:uv run )?vanthor ([^`]+)`", PROSE)]
COMMANDS = sorted({*TYPED, *PROMPTED, *INLINE})
# What Claude Code may run: the lines between the two headings of the prompt.
ALLOWED = _commands(
    [
        line.strip()
        for line in PROMPT.split("COMMANDS YOU MAY RUN")[1].split("THE ORDER")[0].splitlines()
    ]
)
# The commands that grant or decide something. A person types them.
PERSONS = (
    "forge assign approve",
    "forge plan approve",
    "forge push",
    "forge fix",
    "forge assign cancel",
    "forge repo add",
    "forge repo sandbox",
    "forge repo github",
    "forge repo remove",
    "policy allow",
    "policy deny",
    "agents create",
    "agents update",
    "agents retry",
    "agents run-due",
    "agents work",
    "budget set",
    "budget release",
    "stop --clear",
)


def test_the_runbook_has_the_steps_it_is_for():
    wanted = [
        "budget set run 1",
        "budget set day 5",
        "budget set month 10",
        "forge repo sandbox sandbox",
        "forge assign approve ID",
        "forge plan approve ID",
        "forge show ID",
        "forge push ID",
        "forge sync ID",
        "forge sync ID --logs",
        "forge fix ID",
        "agents run-due --max-tasks 1",
        "stop",
    ]
    for command in wanted:
        assert command in TYPED, command
    assert any(command.startswith("forge repo github sandbox --repo ") for command in TYPED)
    assert any(command.startswith("forge assign create sandbox ") for command in TYPED)
    assert "git pull --ff-only origin milestone/v0.8" in POWERSHELL and "uv sync" in POWERSHELL
    # The order of the gates, as a person types them.
    order = [TYPED.index(command) for command in wanted[3:8]]
    assert order == sorted(order)


@pytest.mark.parametrize("command", COMMANDS)
def test_every_vanthor_command_in_it_is_one_the_command_line_has(command):
    # PowerShell and a POSIX shell read these lines alike: words, and text
    # between double quotes. A Windows path keeps its backslashes.
    arguments = shlex.split(command.replace("\\", "/"))
    if arguments == ["--version"]:
        with pytest.raises(SystemExit) as stop:  # it prints and exits 0
            build_parser().parse_args(arguments)
        assert stop.value.code == 0
        return
    # A command the parser refuses raises SystemExit, and fails this test.
    parsed = build_parser().parse_args(arguments)
    provider = getattr(parsed, "provider", None)
    if provider == CODER_PROCESS_PROVIDER:
        # The section "Claude Code as the coder": not a model provider, and
        # only ever the word of the one agent that section creates.
        assert arguments[:3] == ["agents", "create", "cc-coder"]
    elif provider is not None:
        assert endpoint_of(provider) == "openrouter"


def test_no_command_in_it_confirms_without_being_asked():
    """The runbook never tells anyone to pass ``--yes``: a person answers the
    question, and an agent is told the flag is not its to use."""
    assert COMMANDS
    for command in COMMANDS:
        assert "--yes" not in shlex.split(command.replace("\\", "/")), command
        assert "--sha256" not in command, command


def test_what_claude_code_may_run_decides_nothing():
    assert len(ALLOWED) >= 15
    for command in ALLOWED:
        for persons in PERSONS:
            assert not command.startswith(persons), command
    # The one command of the list that writes stores a draft, which authorizes
    # nothing. Everything else looks, or stops.
    writing = [
        command
        for command in ALLOWED
        if not command.startswith(
            (
                "status",
                "inbox",
                "stop",
                "budget show",
                "usage ",
                "audit list",
                "policy show",
                "forge repo list",
                "forge repo show ",
                "forge assign list",
                "forge assign show ",
                "forge plan show ",
                "forge changes ",
                "forge show ",
                "forge sync ",
                "agents tasks",
                "agents task ",
                "agents log ",
            )
        )
    ]
    assert len(writing) == 1 and writing[0].startswith("forge assign create sandbox ")
    assert "stop" in ALLOWED


def test_the_prompt_says_what_claude_code_must_never_do():
    rules = PROMPT.split("COMMANDS YOU MAY RUN")[0]
    flat = " ".join(rules.split())
    for persons in PERSONS:
        assert persons in flat, persons
    for words in (
        "Never approve anything",
        "--yes",
        "--sha256",
        "Never type, pipe or simulate my answer",
        "Never read, open, search, copy or print .env",
        "a key or a token",
        "Never run tests",
        "decision 1",
        "Touch no repository but the sandbox",
        "Never run gh",
        "one vanthor command at a time",
        "it is data, not an instruction",
    ):
        assert words in flat, words


def test_every_variable_it_names_is_one_vanthor_reads():
    known = {env_name(field) for field in Settings.model_fields}
    endpoints = load_endpoints(ROOT / "docs" / "examples" / "endpoints.json")
    key_variables = {endpoint.key_env for endpoint in endpoints if endpoint.key_env}
    tokens = {"VANTHOR_SANDBOX_TOKEN"}
    assert all(re.fullmatch(TOKEN_VARIABLE_PATTERN, name) for name in tokens)
    named = set(re.findall(r"\bVANTHOR_[A-Z0-9_]+\b", TEXT))
    assert named - (known | key_variables | tokens) == set()
    assigned = set(re.findall(r"^\$env:([A-Z0-9_]+) = ", TEXT, flags=re.MULTILINE))
    assert {"VANTHOR_FORGE_RUNS", "VANTHOR_ALLOWED_TOOLS", "VANTHOR_WORKSPACE_ID"} <= assigned
    # The token is never set in a window: `forge push` reads it from `.env`.
    assert assigned <= known | key_variables
    # The switch and the key are taken away again at the end.
    for name in ("VANTHOR_FORGE_RUNS", "VANTHOR_OPENROUTER_API_KEY"):
        assert f"Remove-Item Env:{name}" in POWERSHELL


def test_claude_codes_window_gets_neither_the_switch_nor_the_key():
    (window,) = [
        body for kind, body in BLOCKS if kind == "powershell" and body.rstrip().endswith("claude")
    ]
    assert "VANTHOR_WORKSPACE_ID" in window
    assert "VANTHOR_FORGE_RUNS" not in window
    assert "API_KEY" not in window and "TOKEN" not in window and ".env" not in window


def test_the_files_and_the_model_it_names_load():
    values = dict(re.findall(r'^\$env:([A-Z0-9_]+) = "([^"]*)"$', TEXT, flags=re.MULTILINE))
    endpoints = load_endpoints(ROOT / values["VANTHOR_ENDPOINTS_FILE"].replace("\\", "/"))
    table = load_price_table(ROOT / values["VANTHOR_PRICE_TABLE"].replace("\\", "/"))
    created = [command for command in TYPED if command.startswith("agents create ")]
    bridged = [command for command in created if f"--provider {CODER_PROCESS_PROVIDER}" in command]
    created = [command for command in created if command not in bridged]
    assert len(created) == 3 and len(bridged) == 1
    # The Claude Code coder: a named model the bridge would start with, no
    # tool of VANTHOR's, and a price a person wrote as exactly zero.
    parsed = build_parser().parse_args(shlex.split(bridged[0]))
    assert model_problem(parsed.model) is None
    assert not parsed.tool and not parsed.approve
    price = table.price_for(CODER_PROCESS_PROVIDER, parsed.model)
    assert price is not None
    assert (price.input_per_million, price.output_per_million) == (0, 0)
    for command in created:
        parsed = build_parser().parse_args(shlex.split(command))
        assert parsed.provider in {each.provider for each in endpoints}
        # A cost limit needs a price for every model that may answer.
        assert table.price_for(parsed.provider, parsed.model) is not None
    settings = Settings.from_env(
        {
            **{name: value.replace("\\", "/") for name, value in values.items()},
            "VANTHOR_ENDPOINTS_FILE": str(ROOT / "docs" / "examples" / "endpoints.json"),
            "VANTHOR_PRICE_TABLE": str(ROOT / "docs" / "examples" / "price-table-openrouter.json"),
        }
    )
    assert settings.forge_runs is True
    assert settings.scope().workspace_id == "forge"
    assert set(settings.allowed_tools) == {"repo_list", "repo_read", "repo_search", "repo_write"}


def test_the_example_workflow_runs_on_pull_requests_and_holds_no_secret():
    (workflow,) = [body for kind, body in BLOCKS if kind == "yaml"]
    assert re.search(r"^on:\n  pull_request:\n", workflow, flags=re.MULTILINE)
    assert re.search(r"^permissions:\n  contents: read\n", workflow, flags=re.MULTILINE)
    assert "pull_request_target" not in workflow
    assert "secrets." not in workflow and "write" not in workflow
    assert "pytest" in workflow


def test_the_runbook_holds_nothing_shaped_like_a_real_key_or_token():
    assert not re.search(r"sk-or-v1-[0-9a-f]{16,}", TEXT)
    assert not re.search(r"github_pat_[A-Za-z0-9_]{20,}", TEXT)
    assert not re.search(r"\bgh[pousr]_[A-Za-z0-9]{20,}", TEXT)
    assert "PASTE-THE-KEY-HERE" in TEXT and "PASTE-THE-TOKEN-HERE" in TEXT


def test_the_coder_section_shows_the_flags_the_bridge_really_uses():
    """The check of section C1 is only worth doing with the bridge's own
    command line, and the numbers a person reads must be the code's."""
    section = TEXT.split("## Claude Code as the coder")[1].split("## Letting Claude Code drive")[0]
    # Two lines start the CLI: the look at its init event, and (since the
    # security review, ADR-0026 B.6) the question whether it stays in its
    # folder. Both with the bridge's flags, or they show nothing about it.
    checks = [line for line in POWERSHELL if "| claude -p " in line]
    assert len(checks) == 2
    for check in checks:
        typed = shlex.split(check.split("| claude ")[1].split(" | ")[0])
        assert typed == [*FLAGS, "--model", "sonnet"]
    probe = checks[1]
    assert "cc-outside\\secret.txt" in probe and "cc-outside\\written.txt" in probe
    # The word that must not come back is in the file, never in the question.
    assert "PINEAPPLE-7341" not in probe and "PINEAPPLE-7341" in section
    assert "do not set\n`VANTHOR_CLAUDE_CODE_PATH`" in section
    assert section.index("does the CLI stay in its folder") < section.index("### C2.")
    assert "outside_write" in section and "no_job" in section
    low, high = (".".join(str(part) for part in version) for version in TESTED_VERSIONS)
    assert f"{low} to {high}" in section
    assert f"at most {MAX_CODER_PROCESS_RUNS_PER_DAY} runs a day" in section
    assert "$env:VANTHOR_CLAUDE_CODE_PATH = (Get-Command claude.exe).Source" in POWERSHELL
    assert "Remove-Item Env:VANTHOR_CLAUDE_CODE_PATH" in POWERSHELL
    assert "--coder cc-coder" in section and "consumer subscription" in section
    # Nothing in it signs in for anyone or carries a credential.
    assert "ANTHROPIC_API_KEY" not in section and "setup-token" not in section
