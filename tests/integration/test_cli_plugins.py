"""``vanthor plugins``, ``vanthor policy``, ``vanthor audit`` and what they do to a run (ADR-0018)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from tests.plugin_helpers import (
    EXAMPLE_MODULE,
    EXAMPLE_PLUGIN,
    GOOD_BODY,
    REMEMBER,
    WORD_COUNT,
    Tty,
    manifest_for,
)
from vanthor.cli.main import EXIT_EXECUTION_FAILED, EXIT_OK, EXIT_USAGE, main

DEMO = ("run", "demo", "--scenario", "plugin-demo")


def cli(*argv: str, stdin: io.StringIO | None = None, err: io.StringIO | None = None):
    out, err = io.StringIO(), err or io.StringIO()
    code = main(list(argv), stdout=out, stderr=err, stdin=stdin or io.StringIO())
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith("VANTHOR_") or key == "ANTHROPIC_API_KEY":
            monkeypatch.delenv(key)
    path = tmp_path / "data" / "vanthor.db"
    monkeypatch.setenv("VANTHOR_DB_PATH", str(path))
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", EXAMPLE_MODULE)
    return path


def enable(name: str = EXAMPLE_PLUGIN, *extra: str) -> None:
    code, _out, err = cli("plugins", "enable", name, "--yes", *extra)
    assert code == EXIT_OK, err


def audit(*extra: str) -> list[dict]:
    code, out, _ = cli("audit", "list", "--json", *extra)
    assert code == EXIT_OK
    return json.loads(out)["records"]


def results(json_events: Path) -> list[dict]:
    return [json.loads(line) for line in json_events.read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------------- looking
def test_with_no_plugin_named_there_is_nothing_to_list(db, monkeypatch):
    monkeypatch.delenv("VANTHOR_PLUGIN_MODULES")
    code, out, err = cli("plugins", "list")
    assert code == EXIT_OK and out == "No plugins are available or enabled.\n"
    assert "[PLUGIN] Workspace: user=local, workspace=personal" in err
    assert not db.exists()


def test_list_and_show_read_the_manifest_and_run_nothing(db, monkeypatch):
    monkeypatch.delitem(sys.modules, EXAMPLE_MODULE, raising=False)
    code, out, _ = cli("plugins", "list")
    assert code == EXIT_OK
    assert out.split() == [EXAMPLE_PLUGIN, "available", "0.1.0", "2", "tool(s)"]

    code, out, _ = cli("plugins", "show", EXAMPLE_PLUGIN)
    assert code == EXIT_OK
    assert "Plugin example-notes 0.1.0" in out
    assert f"{WORD_COUNT}  (risk: read_only)" in out
    assert f"{REMEMBER}  (risk: local_write, asks a human for every call)" in out
    assert "declares no capabilities" in out
    assert "max_chars (integer, default 2000)" in out
    assert "state in user=local, workspace=personal: available" in out

    code, out, _ = cli("plugins", "show", EXAMPLE_PLUGIN, "--json")
    shown = json.loads(out)
    assert shown["state"] == "available" and shown["approved"] is None
    assert shown["module"] == EXAMPLE_MODULE and shown["manifest"]["name"] == EXAMPLE_PLUGIN
    assert len(shown["manifest_digest"]) == len(shown["code_digest"]) == 64

    listing = json.loads(cli("plugins", "list", "--json")[1])
    assert listing["plugins"][0]["tools"] == [WORD_COUNT, REMEMBER] and listing["problems"] == []
    assert EXAMPLE_MODULE not in sys.modules and not db.exists()


def test_a_package_that_cannot_be_a_plugin_is_reported(monkeypatch):
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", f"{EXAMPLE_MODULE},json")
    code, out, err = cli("plugins", "list")
    assert code == EXIT_OK and EXAMPLE_PLUGIN in out
    assert "[PLUGIN] Not available: plugin package json has no vanthor-plugin.json" in err
    code, _, err = cli("plugins", "show", "json-tools")
    assert code == EXIT_EXECUTION_FAILED and "no plugin named json-tools is available" in err
    assert "VANTHOR_PLUGIN_MODULES" in err and "not available: plugin package json" in err


def test_names_that_cannot_be_plugins_or_packages_are_usage_errors(monkeypatch):
    code, _, err = cli("plugins", "show", "Not A Plugin\x1b[2J")
    assert code == EXIT_USAGE and "is not a plugin name" in err and "\x1b" not in err
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", "os.path")
    code, _, err = cli("plugins", "list")
    assert code == EXIT_USAGE and "VANTHOR_PLUGIN_MODULES" in err and "top-level" in err


# ---------------------------------------------------------------- enabling
def test_enabling_needs_a_person_or_an_explicit_flag(db, monkeypatch):
    monkeypatch.delitem(sys.modules, EXAMPLE_MODULE, raising=False)
    code, out, err = cli("plugins", "enable", EXAMPLE_PLUGIN, stdin=io.StringIO("yes\n"))
    assert code == EXIT_EXECUTION_FAILED and out == ""
    assert "Enabling a plugin means trusting its code" in err
    assert "Nothing was changed (there is no terminal to ask on: use --yes to approve)." in err
    assert not db.exists()

    code, out, err = cli("plugins", "enable", EXAMPLE_PLUGIN, stdin=Tty("n\n"), err=Tty())
    assert code == EXIT_EXECUTION_FAILED and "Nothing was changed (not approved)." in err
    assert "Enable example-notes 0.1.0 for user=local, workspace=personal? [y/N]" in err
    assert not db.exists()

    code, out, err = cli("plugins", "enable", EXAMPLE_PLUGIN, stdin=Tty("y\n"), err=Tty())
    assert code == EXIT_OK
    assert out.splitlines() == [
        "Enabled example-notes 0.1.0 for user=local, workspace=personal.",
        f"  {REMEMBER}: approval",
        f"  {WORD_COUNT}: allow",
        "  recorded as audit record 1",
    ]
    # Approving a plugin did not run it.
    assert EXAMPLE_MODULE not in sys.modules

    (record,) = audit()
    assert record["type"] == "plugin.enabled" and record["actor"].startswith("os:")
    assert record["execution_id"] is None
    assert record["data"]["confirmation"] == "interactive"
    assert record["data"]["tools"] == {REMEMBER: "approval", WORD_COUNT: "allow"}
    assert record["data"]["plugin"] == EXAMPLE_PLUGIN and record["data"]["capabilities"] == []

    assert cli("plugins", "list")[1].split()[1] == "enabled"
    policy = json.loads(cli("policy", "show", "--json")[1])
    assert policy["source"] == "stored"
    assert policy["policy"]["tools"] == {
        "calculator": "allow",  # the default was carried over, not lost
        REMEMBER: "approval",
        WORD_COUNT: "allow",
    }
    grant = policy["policy"]["plugins"][EXAMPLE_PLUGIN]
    assert grant["module"] == EXAMPLE_MODULE and grant["config"] == {"max_chars": 2000}
    assert grant["tools"] == [WORD_COUNT, REMEMBER]


def test_the_flag_is_recorded_as_a_flag():
    enable()
    assert audit()[0]["data"]["confirmation"] == "preapproved"


def test_configuration_is_validated_stored_and_used(tmp_path):
    for bad, message in (
        ("max_chars", "--set needs KEY=VALUE"),
        ("=5", "--set needs KEY=VALUE"),
        ("max_chars=lots", "'max_chars' must be a integer"),
        ("colour=red", "no configuration value 'colour'"),
    ):
        code, _, err = cli("plugins", "enable", EXAMPLE_PLUGIN, "--yes", "--set", bad)
        assert code != EXIT_OK and message in err, bad
    enable(EXAMPLE_PLUGIN, "--set", "max_chars=5")
    record = audit()[-1]
    # Keys, not values, go into the log.
    assert record["data"]["config_keys"] == ["max_chars"] and "5" not in json.dumps(
        record["data"]["config_keys"]
    )
    events = tmp_path / "events.jsonl"
    assert cli(*DEMO, "--quiet", "--events-file", str(events))[0] == EXIT_OK
    failed = next(e for e in results(events) if e["type"] == "tool.failed")
    assert "longer than 5 characters" in failed["data"]["content"]


def test_an_unknown_plugin_cannot_be_enabled(db):
    code, _, err = cli("plugins", "enable", "no-such-plugin", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "no plugin named no-such-plugin" in err
    assert not db.exists()


# ---------------------------------------------------------------- running
def test_an_enabled_plugins_tools_run_through_policy_and_approval(tmp_path):
    enable()
    events = tmp_path / "events.jsonl"
    code, out, err = cli(*DEMO, "--events-file", str(events))
    assert code == EXIT_OK and out.strip() == "VANTHOR: The plugin demonstration is finished."
    assert "[PLUGIN] Loaded example-notes 0.1.0 (2 tool(s)) for user=local" in err
    assert "[AUDIT] Recording security decisions in" in err
    assert f"granted tools=['calculator', '{REMEMBER}', '{WORD_COUNT}']" in err
    assert '[TOOL] Execution completed. Result: {"characters": 27, "words": 3}' in err
    assert f"[POLICY] Approval requested for {REMEMBER}" in err
    assert "[POLICY] Approval declined" in err
    types = [(r["type"], r["data"].get("tool"), r["data"].get("method")) for r in audit()[1:]]
    assert types == [
        ("policy.allowed", WORD_COUNT, None),
        ("approval.declined", REMEMBER, "non_interactive"),
    ]
    assert not any(e["type"] == "tool.completed" and REMEMBER in str(e) for e in results(events))


def test_approval_on_the_command_line_and_at_the_terminal(tmp_path):
    enable()
    events = tmp_path / "events.jsonl"
    assert cli(*DEMO, "--quiet", "--approve", REMEMBER, "--events-file", str(events))[0] == EXIT_OK
    completed = [e["data"]["tool"] for e in results(events) if e["type"] == "tool.completed"]
    assert completed == [WORD_COUNT, REMEMBER]
    assert audit()[-1]["data"]["method"] == "preapproved"

    # --approve names a tool. It doesn't approve everything.
    cli(*DEMO, "--quiet", "--approve", "calculator")
    assert audit()[-1]["type"] == "approval.declined"

    err = Tty()
    code, _, shown = cli(*DEMO, stdin=Tty("yes\n"), err=err)
    assert code == EXIT_OK
    assert (
        f"[APPROVAL] The model wants to call {REMEMBER} (plugin example-notes, risk: local_write)"
        in shown
    )
    assert '[APPROVAL] Arguments, as the model wrote them: {"note": "release gate"}' in shown
    assert "[POLICY] Approval granted" in shown
    assert (audit()[-1]["type"], audit()[-1]["data"]["method"]) == (
        "approval.granted",
        "interactive",
    )

    cli(*DEMO, stdin=Tty("\n"), err=Tty())
    assert (audit()[-1]["type"], audit()[-1]["data"]["method"]) == (
        "approval.declined",
        "interactive",
    )


def test_quiet_and_json_runs_print_no_plugin_or_audit_lines():
    enable()
    assert cli(*DEMO, "--quiet")[2] == ""
    code, out, err = cli(*DEMO, "--json")
    assert code == EXIT_OK and err == "" and json.loads(out)["tool_calls"] == 2


def test_tools_lists_this_workspaces_tools_and_what_policy_says(monkeypatch):
    lines = cli("tools")[1].splitlines()
    assert len(lines) == 1 and lines[0].split()[:4] == [
        "calculator",
        "read_only",
        "granted",
        "built-in",
    ]
    enable()
    rows = [line.split()[:4] for line in cli("tools")[1].splitlines()]
    assert rows == [
        ["calculator", "read_only", "granted", "built-in"],
        [REMEMBER, "local_write", "approval", EXAMPLE_PLUGIN],
        [WORD_COUNT, "read_only", "granted", EXAMPLE_PLUGIN],
    ]
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "household")
    assert len(cli("tools")[1].splitlines()) == 1


def test_deny_tool_still_wins_for_one_run():
    enable()
    code, _, err = cli(*DEMO, "--deny-tool", WORD_COUNT)
    assert code == EXIT_OK and f"[POLICY] Denied: tool '{WORD_COUNT}' is denied for this run" in err
    assert audit()[-2]["type"] == "policy.denied"


# ---------------------------------------------------------------- disabling
def test_disabling_removes_the_plugin_and_its_rules(monkeypatch):
    code, _, err = cli("plugins", "disable", EXAMPLE_PLUGIN)
    assert code == EXIT_EXECUTION_FAILED and "is not enabled for user=local" in err
    enable()
    # It works without the package, and without a terminal or a flag.
    monkeypatch.delenv("VANTHOR_PLUGIN_MODULES")
    assert cli("plugins", "list")[1].split()[:2] == [EXAMPLE_PLUGIN, "missing"]
    code, out, _ = cli("plugins", "disable", EXAMPLE_PLUGIN)
    assert code == EXIT_OK and "Disabled example-notes" in out and "audit record 2" in out
    policy = json.loads(cli("policy", "show", "--json")[1])["policy"]
    assert policy == {"version": 1, "tools": {"calculator": "allow"}, "plugins": {}}
    assert [r["type"] for r in audit()] == ["plugin.enabled", "plugin.disabled"]
    code, _, err = cli(*DEMO)
    assert code == EXIT_OK and f"unknown tool: '{WORD_COUNT}'" in err


def test_disabling_one_plugin_leaves_a_similarly_named_plugins_rules_alone(
    plugin_factory, monkeypatch
):
    """`notes` owns `notes_*` by prefix, and so does every tool of `notes-extra`."""
    short = plugin_factory.make("notes")
    long = plugin_factory.make("notes-extra")
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", f"{short},{long}")
    enable("notes")
    enable("notes-extra")
    assert cli("plugins", "disable", "notes")[0] == EXIT_OK
    policy = json.loads(cli("policy", "show", "--json")[1])["policy"]
    assert policy["tools"] == {"calculator": "allow", "notes_extra_echo": "allow"}
    assert list(policy["plugins"]) == ["notes-extra"]
    rows = [line.split()[:4] for line in cli("tools")[1].splitlines()]
    assert ["notes_extra_echo", "read_only", "granted", "notes-extra"] in rows


# ---------------------------------------------------------------- a plugin that changed
@pytest.fixture
def probe(plugin_factory, monkeypatch):
    module = plugin_factory.make("probe")
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", module)
    enable("probe")
    return plugin_factory.directory(module)


def test_changed_files_stop_the_run_until_the_plugin_is_approved_again(probe, db):
    assert cli("run", "Calculate 2 plus 2", "--quiet")[0] == EXIT_OK
    (probe / "__init__.py").write_text(GOOD_BODY + "\n# and something new\n", encoding="utf-8")

    code, out, err = cli("run", "Calculate 2 plus 2")
    assert code == EXIT_USAGE and out == ""
    assert "the files of plugin probe have changed since it was approved" in err
    assert "vanthor plugins enable probe" in err and "vanthor plugins disable probe" in err
    assert cli("tools")[0] == EXIT_EXECUTION_FAILED
    assert cli("plugins", "list")[1].split()[1] == "changed"
    assert "have changed since it was approved" in cli("plugins", "show", "probe")[1]
    refused = audit()[-1]
    assert refused["type"] == "plugin.refused" and refused["data"]["plugin"] == "probe"

    enable("probe")
    assert cli("run", "Calculate 2 plus 2", "--quiet")[0] == EXIT_OK
    assert cli("plugins", "list")[1].split()[1] == "enabled"


def test_a_changed_manifest_stops_the_run(probe):
    manifest = manifest_for("probe", version="2.0.0", capabilities=["network"])
    (probe / "vanthor-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    code, _, err = cli("run", "Calculate 2 plus 2")
    assert code == EXIT_USAGE
    assert (
        "plugin probe has a different manifest from the one that was approved (now version 2.0.0)"
        in err
    )


def test_a_missing_plugin_stops_the_run(probe, monkeypatch):
    monkeypatch.delenv("VANTHOR_PLUGIN_MODULES")
    code, _, err = cli("run", "Calculate 2 plus 2")
    assert code == EXIT_USAGE and "is enabled in this workspace but is not available" in err
    # Another workspace never enabled it and is not affected.
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "household")
    assert cli("run", "Calculate 2 plus 2", "--quiet")[0] == EXIT_OK


def test_a_plugin_moved_to_another_package_stops_the_run(probe, plugin_factory, monkeypatch):
    other = plugin_factory.make("probe")
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", other)
    code, _, err = cli("run", "Calculate 2 plus 2")
    assert code == EXIT_USAGE and "and is now offered by package" in err


def test_a_plugin_that_registers_more_than_it_declared_stops_the_run(plugin_factory, monkeypatch):
    body = GOOD_BODY.replace(
        "    return [",
        "    extra = Tool(name='shell', description='d', args_model=Args,\n"
        "                 handler=lambda a, c: None)\n    return [extra, ",
    )
    module = plugin_factory.make("probe", body=body)
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", module)
    enable("probe")  # the manifest looks fine: nothing has run yet
    code, _, err = cli("run", "Calculate 2 plus 2")
    assert code == EXIT_USAGE
    assert "plugin probe tried to register 'shell', which its manifest does not declare" in err
    assert audit()[-1]["type"] == "plugin.refused"


def test_approving_again_keeps_chosen_rules_only_while_the_manifest_is_the_same(
    plugin_factory, monkeypatch
):
    manifest = manifest_for("probe", tools=[{"name": "probe_echo", "risk": "local_write"}])
    body = GOOD_BODY.replace(
        "handler=",
        "risk=__import__('vanthor.tools').tools.RiskLevel.LOCAL_WRITE,\n            handler=",
    )
    module = plugin_factory.make("probe", body=body, manifest=manifest)
    monkeypatch.setenv("VANTHOR_PLUGIN_MODULES", module)
    directory = plugin_factory.directory(module)

    def rule() -> str:
        return json.loads(cli("policy", "show", "--json")[1])["policy"]["tools"]["probe_echo"]

    enable("probe")
    assert rule() == "approval"  # a tool that writes starts with a human in the loop
    assert cli("policy", "allow", "probe_echo", "--yes")[0] == EXIT_OK
    # Only the code changed: the person's choice stands.
    (directory / "__init__.py").write_text(body + "\n# edited\n", encoding="utf-8")
    enable("probe")
    assert rule() == "allow"
    # The manifest changed: "allow" was given to a different declaration.
    changed = manifest | {"version": "1.1.0"}
    (directory / "vanthor-plugin.json").write_text(json.dumps(changed), encoding="utf-8")
    enable("probe")
    assert rule() == "approval"
    # A tool the new manifest no longer declares loses its rule.
    renamed = changed | {"tools": [{"name": "probe_other", "risk": "read_only"}]}
    (directory / "vanthor-plugin.json").write_text(json.dumps(renamed), encoding="utf-8")
    enable("probe")
    tools = json.loads(cli("policy", "show", "--json")[1])["policy"]["tools"]
    assert tools == {"calculator": "allow", "probe_other": "allow"}


# ---------------------------------------------------------------- policy
def test_the_default_policy_is_shown_without_creating_anything(db, monkeypatch):
    code, out, _ = cli("policy", "show")
    assert code == EXIT_OK
    assert out.splitlines()[0] == "Policy for user=local, workspace=personal: default"
    assert "calculator" in out and "allow" in out and "Plugins enabled here:\n  (none)" in out
    shown = json.loads(cli("policy", "show", "--json")[1])
    assert shown["source"] == "default" and shown["builtin_allowlist"] == ["calculator"]
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", ",")
    assert "Tools (a tool with no rule is denied):\n  (none)" in cli("policy", "show")[1]
    assert not db.exists()


def test_policy_changes_are_confirmed_when_they_widen_and_always_recorded(db):
    # Narrowing: no question, no flag.
    code, out, _ = cli("policy", "require-approval", "calculator")
    assert code == EXIT_OK and "calculator: allow -> approval for user=local" in out
    assert cli("policy", "require-approval", "calculator")[1].startswith("Nothing to change")
    code, _, err = cli("run", "Calculate 25 multiplied by 17")
    assert "[POLICY] Approval declined" in err
    assert cli("run", "Calculate 25 multiplied by 17", "--approve", "calculator", "--quiet")[1] == (
        "VANTHOR: The result is 425.\n"
    )

    # Widening: a person, or the flag.
    code, out, err = cli("policy", "allow", "calculator")
    assert code == EXIT_EXECUTION_FAILED and "use --yes to confirm" in err
    code, _, err = cli("policy", "allow", "calculator", stdin=Tty("no\n"), err=Tty())
    assert code == EXIT_EXECUTION_FAILED and "Nothing was changed (not confirmed)." in err
    assert (
        "Change calculator from approval to allow for user=local, workspace=personal? [y/N]" in err
    )
    assert cli("policy", "allow", "calculator", stdin=Tty("y\n"), err=Tty())[0] == EXIT_OK

    code, out, _ = cli("policy", "deny", "calculator")
    assert code == EXIT_OK and "calculator: allow -> deny" in out
    assert cli("policy", "deny", "calculator")[1].startswith(
        "Nothing to change: calculator is already denied"
    )
    code, _, err = cli("run", "Calculate 25 multiplied by 17")
    assert "[POLICY] Denied: tool 'calculator' is not granted by policy" in err
    # From no rule to "approval" is a grant too.
    assert cli("policy", "require-approval", "calculator")[0] == EXIT_EXECUTION_FAILED
    assert cli("policy", "require-approval", "calculator", "--yes")[0] == EXIT_OK

    changes = [
        (r["data"]["from"], r["data"]["to"], r["data"]["confirmation"])
        for r in audit("--type", "policy.changed")
    ]
    assert changes == [
        ("allow", "approval", "not_required"),
        ("approval", "allow", "interactive"),
        ("allow", "deny", "not_required"),
        ("deny", "approval", "preapproved"),
    ]
    assert cli("audit", "verify")[0] == EXIT_OK


def test_a_rule_can_only_name_a_tool_that_exists_in_the_workspace(db, monkeypatch):
    code, _, err = cli("policy", "allow", "shell", "--yes")
    assert code == EXIT_EXECUTION_FAILED and "no tool named shell exists" in err
    code, _, err = cli("policy", "allow", WORD_COUNT, "--yes")
    assert code == EXIT_EXECUTION_FAILED and "once the plugin is enabled" in err
    code, _, err = cli("policy", "allow", "Not A Tool", "--yes")
    assert code == EXIT_USAGE and "is not a tool name" in err
    assert cli("policy", "deny", "shell")[1].startswith("Nothing to change")
    assert not db.exists()

    enable()
    code, _, err = cli("policy", "allow", REMEMBER, "--yes")
    assert code == EXIT_OK and "asks for approval itself" in err
    # The rule says allow, the tool still asks: the runtime holds that line.
    cli(*DEMO, "--quiet")
    assert audit()[-1]["type"] == "approval.declined"
    # With the package gone its rules can still be tightened and removed.
    monkeypatch.delenv("VANTHOR_PLUGIN_MODULES")
    assert cli("policy", "require-approval", WORD_COUNT)[0] == EXIT_OK
    assert cli("policy", "deny", WORD_COUNT)[0] == EXIT_OK


def test_the_environment_allowlist_stays_a_ceiling_over_a_stored_policy(monkeypatch):
    enable()
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", ",")
    assert "denied anyway: not in VANTHOR_ALLOWED_TOOLS" in cli("policy", "show")[1]
    _, _, err = cli("run", "Calculate 25 multiplied by 17")
    assert "[POLICY] Denied: tool 'calculator' is not granted by policy" in err
    # And it can't grant a plugin's tool in a workspace that didn't enable the plugin.
    monkeypatch.setenv("VANTHOR_ALLOWED_TOOLS", f"calculator,{WORD_COUNT},{REMEMBER}")
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "household")
    _, _, err = cli(*DEMO)
    assert f"unknown tool: '{WORD_COUNT}'" in err and "granted tools=['calculator']" in err


def test_a_stored_policy_that_is_not_valid_stops_everything(db):
    enable()
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            'UPDATE workspace_policies SET document = \'{"tools": {"calculator": "always"}}\''
        )
    for argv, expected in (
        (("run", "Calculate 1 plus 1"), EXIT_USAGE),
        (("tools",), EXIT_EXECUTION_FAILED),
        (("policy", "show"), EXIT_EXECUTION_FAILED),
        (("policy", "deny", "calculator"), EXIT_EXECUTION_FAILED),
        (("plugins", "list"), EXIT_EXECUTION_FAILED),
    ):
        code, out, err = cli(*argv)
        # Never the default instead: that might allow what the document didn't.
        assert code == expected and "can't be used" in err and "VANTHOR:" not in out, argv


def test_a_change_that_cannot_be_recorded_is_not_made(db, monkeypatch):
    from vanthor.cli import security

    monkeypatch.setattr(security, "actor", lambda: "os:" + "x" * 200)  # too long for a record
    code, _, err = cli("policy", "deny", "calculator")
    assert code == EXIT_EXECUTION_FAILED and "can't be described in one audit record" in err
    assert not db.exists()
    assert json.loads(cli("policy", "show", "--json")[1])["source"] == "default"


# ---------------------------------------------------------------- audit
def test_an_empty_or_missing_log_is_empty_and_stays_missing(db):
    code, out, err = cli("audit", "list")
    assert code == EXIT_OK and out == "No audit records.\n" and "[AUDIT] Database:" in err
    code, out, _ = cli("audit", "verify")
    assert code == EXIT_OK and out.startswith("OK: 0 audit record(s)")
    assert json.loads(cli("audit", "verify", "--json")[1])["head"] == "0" * 64
    assert not db.exists()
    # A database from before the audit log existed is not migrated by looking.
    assert cli("run", "Calculate 1 plus 1", "--save", "--quiet")[0] == EXIT_OK
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("DROP TABLE audit_log")
        connection.execute("DROP TABLE workspace_policies")
        connection.execute("PRAGMA user_version = 3")
    before = db.read_bytes()
    assert cli("audit", "list")[1] == "No audit records.\n"
    assert cli("audit", "verify")[0] == EXIT_OK and db.read_bytes() == before


def test_a_plain_run_is_not_audited_unless_asked(db, monkeypatch):
    assert cli("run", "Calculate 25 multiplied by 17", "--quiet")[0] == EXIT_OK
    assert not db.exists()
    monkeypatch.setenv("VANTHOR_AUDIT", "true")
    code, _, err = cli("run", "Calculate 25 multiplied by 17")
    assert code == EXIT_OK and "[AUDIT] Recording security decisions in" in err
    (record,) = audit()
    assert record["type"] == "policy.allowed" and record["data"]["tool"] == "calculator"
    assert record["actor"] == "runtime" and record["execution_id"].startswith("exe_")
    assert json.loads(cli("policy", "show", "--json")[1])["source"] == "default"


def test_list_shows_records_and_takes_a_limit_and_a_type(monkeypatch):
    enable()
    cli(*DEMO, "--quiet")
    code, out, _ = cli("audit", "list")
    lines = out.splitlines()
    assert code == EXIT_OK and len(lines) == 3
    assert lines[0].startswith("#1 ") and "plugin.enabled" in lines[0] and "os:" in lines[0]
    assert "plugin=example-notes version=0.1.0 confirmation=preapproved" in lines[0]
    assert f"tool={WORD_COUNT} plugin=example-notes (exe_" in lines[1]
    assert f"approval.declined  runtime        tool={REMEMBER} method=non_interactive" in lines[2]
    assert len(cli("audit", "list", "--limit", "2")[1].splitlines()) == 2
    assert [r["type"] for r in audit("--type", "approval.")] == ["approval.declined"]
    for bad in ("0", "10001"):
        code, _, err = cli("audit", "list", "--limit", bad)
        assert code == EXIT_USAGE and "--limit must be between" in err
    cli(*DEMO, "--deny-tool", WORD_COUNT, "--quiet")
    assert (
        "reason: tool 'example_notes_word_count' is denied for this run" in cli("audit", "list")[1]
    )
    # Another workspace sees none of it.
    monkeypatch.setenv("VANTHOR_WORKSPACE_ID", "household")
    assert cli("audit", "list")[1] == "No audit records.\n"


def test_verify_finds_an_edit_and_a_cut(db):
    enable()
    cli(*DEMO, "--quiet")
    code, out, _ = cli("audit", "verify")
    assert code == EXIT_OK and out.startswith("OK: 3 audit record(s) for user=local")
    head = json.loads(cli("audit", "verify", "--json")[1])["head"]
    assert f"  head: {head}" in out and "--expect-head" in out
    assert cli("audit", "verify", "--expect-head", head.upper())[0] == EXIT_OK
    code, _, err = cli("audit", "verify", "--expect-head", "abc")
    assert code == EXIT_USAGE and "64-character hexadecimal" in err

    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("DROP TRIGGER audit_log_no_update")
        connection.execute("DROP TRIGGER audit_log_no_delete")
        connection.execute("DELETE FROM audit_log WHERE sequence = 3")
    # A cut end still verifies by itself. Only the noted head tells.
    assert cli("audit", "verify")[0] == EXIT_OK
    code, out, _ = cli("audit", "verify", "--expect-head", head)
    assert code == EXIT_EXECUTION_FAILED and out.startswith("MISMATCH:")
    mismatch = json.loads(cli("audit", "verify", "--expect-head", head, "--json")[1])
    assert mismatch["ok"] is False and mismatch["broken_at"] is None

    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("UPDATE audit_log SET actor = 'os:nobody' WHERE sequence = 1")
    code, out, _ = cli("audit", "verify")
    assert code == EXIT_EXECUTION_FAILED
    assert out.startswith("BROKEN: audit record 1 of 2 for user=local, workspace=personal")
    broken = json.loads(cli("audit", "verify", "--json")[1])
    assert (broken["ok"], broken["broken_at"]) == (False, 1)


def test_a_database_that_cannot_be_read_is_an_error_not_an_empty_log(db):
    db.parent.mkdir(parents=True)
    db.write_bytes(b"not a database at all " * 50)
    for argv in (("audit", "list"), ("audit", "verify"), ("policy", "show"), ("plugins", "list")):
        code, _, err = cli(*argv)
        assert code == EXIT_EXECUTION_FAILED and err.startswith("error: "), argv
    assert cli("run", "Calculate 1 plus 1")[0] == EXIT_USAGE
