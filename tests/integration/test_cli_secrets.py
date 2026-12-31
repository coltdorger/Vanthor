"""``vanthor secrets``: names in, names out, never a value (ADR-0018, slice 2)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from tests.plugin_helpers import (
    EXAMPLE_MODULE,
    EXAMPLE_PLUGIN,
    LEAKY_BODY,
    SECRET_NAME,
    Tty,
    leaky_manifest,
)
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main

CANARY = "canary-7f3a-not-a-real-token"
VARIABLE = "NOTES_SERVICE_TOKEN"


def cli(*argv: str, stdin: io.StringIO | None = None, err: io.StringIO | None = None):
    stream = Tty if argv[0] in {"run", "tools"} else io.StringIO
    out, err = io.StringIO(), err or stream()
    code = main(list(argv), stdout=out, stderr=err, stdin=stdin or stream())
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path, plugin_factory) -> Path:
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    module = plugin_factory.make(EXAMPLE_PLUGIN, body=LEAKY_BODY, manifest=leaky_manifest())
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", module)
    monkeypatch.setenv(VARIABLE, CANARY)
    return path


def enable() -> None:
    code, _out, err = cli("plugins", "enable", EXAMPLE_PLUGIN, "--yes")
    assert code == EXIT_OK, err


def listed() -> list[dict]:
    code, out, _ = cli("secrets", "list", "--json")
    assert code == EXIT_OK
    return json.loads(out)["secrets"]


def audit() -> list[dict]:
    return json.loads(cli("audit", "list", "--json")[1])["records"]


def test_enabling_shows_which_secrets_a_plugin_asks_for(db):
    code, out, _ = cli("plugins", "show", EXAMPLE_PLUGIN)
    assert code == EXIT_OK
    assert "asks to be handed these secrets" in out and "vanthor secrets map" in out
    assert f"{SECRET_NAME}" in out and "The token for the notes service." in out
    assert "signing_key" in out

    err = Tty()
    main(["plugins", "enable", EXAMPLE_PLUGIN], stdout=io.StringIO(), stderr=err, stdin=Tty("n\n"))
    assert SECRET_NAME in err.getvalue() and "secrets" in err.getvalue()

    enable()
    enabled = next(r for r in audit() if r["type"] == "plugin.enabled")
    assert enabled["data"]["secrets"] == [SECRET_NAME, "signing_key"]
    assert enabled["data"]["capabilities"] == ["secrets"]


def test_nothing_is_listed_or_created_before_a_plugin_asks(db):
    code, out, _ = cli("secrets", "list")
    assert code == EXIT_OK
    assert out == "No plugin enabled for user=local, workspace=personal asks for a secret.\n"
    assert not db.exists()


def test_list_shows_names_and_whether_set_and_never_a_value(db, monkeypatch):
    enable()
    assert listed() == [
        {
            "plugin": EXAMPLE_PLUGIN,
            "name": name,
            "variable": None,
            "set": False,
            "too_short": False,
        }
        for name in (SECRET_NAME, "signing_key")
    ]
    assert cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE, "--yes")[0] == EXIT_OK
    assert listed()[0] == {
        "plugin": EXAMPLE_PLUGIN,
        "name": SECRET_NAME,
        "variable": VARIABLE,
        "set": True,
        "too_short": False,
    }
    code, out, err = cli("secrets", "list")
    assert code == EXIT_OK
    assert f"from {VARIABLE}: set" in out and "not mapped (vanthor secrets map ...)" in out
    assert CANARY not in out + err + cli("secrets", "list", "--json")[1]

    monkeypatch.delenv(VARIABLE)
    assert listed()[0]["set"] is False
    assert f"from {VARIABLE}: NOT SET in this shell" in cli("secrets", "list")[1]
    # Set, but to nothing: that is not a secret either.
    monkeypatch.setenv(VARIABLE, "")
    assert listed()[0]["set"] is False
    # Set, and too short to be handed out: said, without saying how short.
    monkeypatch.setenv(VARIABLE, "hunter2")
    assert (listed()[0]["set"], listed()[0]["too_short"]) == (True, True)
    code, out, err = cli("secrets", "list")
    assert f"from {VARIABLE}: too short (under 8 characters)" in out
    assert "hunter2" not in out + err + cli("secrets", "list", "--json")[1]


def test_mapping_needs_a_person_and_is_audited_without_any_value(db):
    enable()
    code, out, err = cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE)
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "Nothing was changed (there is no terminal to ask on: use --yes to confirm)." in err
    code, _, err = cli(
        "secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE, stdin=Tty("n\n"), err=Tty()
    )
    assert code == EXIT_EXECUTION_FAILED and "Nothing was changed (not confirmed)." in err
    assert (
        f"Hand plugin {EXAMPLE_PLUGIN} the value of {VARIABLE} as its secret '{SECRET_NAME}', "
        "in user=local, workspace=personal? [y/N]"
    ) in err
    assert listed()[0]["variable"] is None

    code, out, err = cli(
        "secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE, stdin=Tty("y\n"), err=Tty()
    )
    assert code == EXIT_OK
    assert f"{EXAMPLE_PLUGIN} {SECRET_NAME}: from {VARIABLE}, for user=local" in out
    record = audit()[-1]
    assert record["type"] == "secret.mapped"
    assert len(record["data"].pop("policy_sha256")) == 64
    assert record["data"] == {
        "plugin": EXAMPLE_PLUGIN,
        "secret": SECRET_NAME,
        "variable": VARIABLE,
        "confirmation": "interactive",
    }
    assert CANARY not in out + err + json.dumps(audit())
    assert CANARY.encode() not in db.read_bytes()

    code, out, _ = cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE)
    assert code == EXIT_OK and "Nothing to change" in out
    policy = json.loads(cli("policy", "show", "--json")[1])
    assert json.dumps(policy).count(VARIABLE) >= 1 and CANARY not in json.dumps(policy)
    assert cli("audit", "verify")[0] == EXIT_OK


def test_unmapping_takes_away_without_a_question(db):
    enable()
    code, out, _ = cli("secrets", "unmap", EXAMPLE_PLUGIN, SECRET_NAME)
    assert code == EXIT_OK and "Nothing to change" in out
    cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE, "--yes")
    code, out, _ = cli("secrets", "unmap", EXAMPLE_PLUGIN, SECRET_NAME)
    assert code == EXIT_OK and "no longer mapped" in out
    assert listed()[0]["variable"] is None
    assert audit()[-1]["type"] == "secret.unmapped"
    data = audit()[-1]["data"]
    assert (data["plugin"], data["secret"]) == (EXAMPLE_PLUGIN, SECRET_NAME)
    assert "variable" not in data


def test_a_pasted_value_is_refused_and_never_echoed(db):
    enable()
    pasted = "sk-live/9f8e7d6c+b5a4=="
    code, out, err = cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, pasted, "--yes")
    assert code == EXIT_USAGE
    assert "must be the NAME of an environment variable" in err and "shell history" in err
    assert pasted not in out + err
    assert listed()[0]["variable"] is None
    assert pasted.encode() not in db.read_bytes()


@pytest.mark.parametrize(
    "variable",
    ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "VANTHOR_AUDIT_KEY", "vanthor_db_path"],
)
def test_the_harness_own_variables_are_never_handed_to_a_plugin(db, variable):
    enable()
    code, _, err = cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, variable, "--yes")
    assert code == EXIT_USAGE and "configures VANTHOR itself" in err
    assert listed()[0]["variable"] is None


def test_only_what_was_approved_can_be_mapped(db, monkeypatch):
    # Not enabled at all.
    code, _, err = cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE, "--yes")
    assert code == EXIT_EXECUTION_FAILED and "is not enabled in this workspace" in err
    enable()
    # A name the manifest never declared.
    code, _, err = cli("secrets", "map", EXAMPLE_PLUGIN, "root_password", VARIABLE, "--yes")
    assert code == EXIT_EXECUTION_FAILED
    assert "was not approved to be handed a secret named 'root_password'" in err
    # Things that are not names.
    assert cli("secrets", "map", "Not A Plugin", SECRET_NAME, VARIABLE, "--yes")[0] == EXIT_USAGE
    code, _, err = cli("secrets", "map", EXAMPLE_PLUGIN, "BAD NAME\x1b[2J", VARIABLE, "--yes")
    assert code == EXIT_USAGE and "\x1b" not in err
    # A plugin without the capability: the example plugin itself.
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "plain")
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", EXAMPLE_MODULE)
    enable()
    code, _, err = cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE, "--yes")
    assert code == EXIT_EXECUTION_FAILED and "was not approved" in err


def test_mappings_belong_to_one_workspace_and_end_with_the_plugin(db, monkeypatch):
    enable()
    cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE, "--yes")
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "other")
    assert listed() == []
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "personal")
    assert cli("plugins", "disable", EXAMPLE_PLUGIN)[0] == EXIT_OK
    assert listed() == []
    # Enabling again is a new approval, and starts with nothing mapped.
    enable()
    assert [row["variable"] for row in listed()] == [None, None]


def test_a_run_says_which_secrets_are_missing_by_name(db, monkeypatch):
    enable()
    code, _, err = cli("run", "demo", "--scenario", "plugin-demo")
    assert code == EXIT_OK
    assert f"[SECRETS] {EXAMPLE_PLUGIN}: secret {SECRET_NAME} is not mapped" in err
    cli("secrets", "map", EXAMPLE_PLUGIN, SECRET_NAME, VARIABLE, "--yes")
    monkeypatch.delenv(VARIABLE)
    _, _, err = cli("run", "demo", "--scenario", "plugin-demo")
    assert (
        f"[SECRETS] {EXAMPLE_PLUGIN}: secret {SECRET_NAME} has no value: its variable is not set"
        in err
    )
