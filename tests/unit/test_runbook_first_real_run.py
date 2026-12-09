"""The runbook for the first real run names only things that exist.

``docs/runbooks/first-real-run.md`` is followed by a person with a real key
and real money. A command in it that the command line does not have, or a
setting VANTHOR does not read, would be found at the worst moment. So every
``vanthor`` command in its PowerShell blocks is parsed by the real parser,
every ``$env:VANTHOR_...`` is a real setting or the key variable the example
endpoints file names, and every file it points at loads.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

from vanthor.cli.main import build_parser
from vanthor.config.settings import Settings, env_name
from vanthor.gateway.accounting import load_price_table
from vanthor.gateway.factory import chain_of, load_routes_file
from vanthor.gateway.openai_compat import endpoint_of, load_endpoints

ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = ROOT / "docs" / "runbooks" / "first-real-run.md"
TEXT = RUNBOOK.read_text(encoding="utf-8")
BLOCKS = re.findall(r"```powershell\n(.*?)```", TEXT, flags=re.DOTALL)
LINES = [line.strip() for block in BLOCKS for line in block.splitlines() if line.strip()]
COMMANDS = [line[len("uv run vanthor ") :] for line in LINES if line.startswith("uv run vanthor ")]
ASSIGNED = dict(
    re.fullmatch(r'\$env:([A-Z0-9_]+) = "([^"]*)"', line).groups()  # type: ignore[union-attr]
    for line in LINES
    if line.startswith("$env:")
)


def test_the_runbook_has_the_steps_it_is_for():
    wanted = [
        "budget set run 1",
        "budget set day 5",
        "budget set month 10",
        "budget show",
        "usage --by route",
        "usage --by model",
        "stop",
    ]
    for command in wanted:
        assert command in COMMANDS, command
    runs = [command for command in COMMANDS if command.startswith("run ")]
    real = [command for command in runs if "--provider compat_openrouter" in command]
    assert any("--stream" in command for command in real)
    assert any("--stream" not in command for command in real)
    assert "git pull --ff-only origin milestone/v0.8" in LINES and "uv sync" in LINES


@pytest.mark.parametrize("command", COMMANDS)
def test_every_vanthor_command_in_it_is_one_the_command_line_has(command):
    # PowerShell and a POSIX shell read these lines alike: words, and text
    # between double quotes.
    arguments = shlex.split(command)
    if arguments == ["--version"]:
        with pytest.raises(SystemExit) as stop:  # it prints and exits 0
            build_parser().parse_args(arguments)
        assert stop.value.code == 0
        return
    # A command the parser refuses raises SystemExit, and fails this test.
    parsed = build_parser().parse_args(arguments)
    provider = getattr(parsed, "provider", None)
    if provider is not None:
        assert endpoint_of(provider) is not None or chain_of(provider) is not None


def test_every_setting_it_sets_is_one_vanthor_reads():
    known = {env_name(field) for field in Settings.model_fields}
    endpoints = load_endpoints(ROOT / "docs" / "examples" / "endpoints.json")
    key_variables = {endpoint.key_env for endpoint in endpoints if endpoint.key_env}
    assert ASSIGNED, "the runbook sets nothing"
    for name in ASSIGNED:
        assert name in known | key_variables, name
    # The key is set in the window once, on purpose wrong, and taken away again.
    assert ASSIGNED["VANTHOR_OPENROUTER_API_KEY"] == "sk-or-this-is-not-a-key"
    assert "Remove-Item Env:VANTHOR_OPENROUTER_API_KEY" in LINES


def test_the_files_it_points_at_load_and_name_what_its_commands_name():
    path = {
        name: ROOT / value.replace("\\", "/") for name, value in ASSIGNED.items() if "\\" in value
    }
    endpoints = {each.provider: each for each in load_endpoints(path["VANTHOR_ENDPOINTS_FILE"])}
    table = load_price_table(path["VANTHOR_PRICE_TABLE"])
    chains = load_routes_file(path["VANTHOR_ROUTES_FILE"]).chains
    for command in COMMANDS:
        if not command.startswith("run "):
            continue
        parsed = build_parser().parse_args(shlex.split(command))
        if parsed.provider is None:
            assert table.price_for("mock", "mock-arithmetic-1") is not None  # the rehearsal
        elif (chain := chain_of(parsed.provider)) is not None:
            for route in chains[chain]:
                assert route.provider in endpoints and route.model is not None
                assert table.price_for(route.provider, route.model) is not None
        else:
            assert parsed.provider in endpoints
            assert table.price_for(parsed.provider, parsed.model) is not None
    # Settings built from what the runbook sets are settings VANTHOR accepts.
    settings = Settings.from_env(
        {
            **{name: str(value) for name, value in path.items()},
            "VANTHOR_WORKSPACE_ID": ASSIGNED["VANTHOR_WORKSPACE_ID"],
            "VANTHOR_PROVIDER": "compat_openrouter",
            "VANTHOR_MODEL": "amazon/ergo-1.0",
        }
    )
    assert settings.scope().workspace_id == "trial"


def test_the_runbook_holds_nothing_shaped_like_a_real_key():
    assert not re.search(r"sk-or-v1-[0-9a-f]{16,}", TEXT)
    assert "PASTE-THE-KEY-HERE" in TEXT
