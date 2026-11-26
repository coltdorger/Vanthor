"""What the security evaluation covers, as a list that is checked.

``COVERAGE`` is the index a person reads (SECURITY.md points here). The test
below keeps it true: every test of the suite is listed under exactly one
heading, every listed name is a test that exists, and a test's docstring
starts with the word its heading promises.
"""

from __future__ import annotations

import ast
from pathlib import Path

HERE = Path(__file__).parent
GUARANTEED, NOT_PREVENTED = "GUARANTEED", "NOT PREVENTED"

COVERAGE: dict[str, dict[str, str]] = {
    "The provider's API key and the harness's settings": {
        "test_the_child_does_not_inherit_api_keys_or_harness_settings": GUARANTEED,
        "test_network_settings_reach_only_a_plugin_granted_the_network": GUARANTEED,
        "test_the_environment_allowlist_refuses_credential_shaped_names": GUARANTEED,
        "test_secrets_arrive_per_call_and_not_through_the_environment": GUARANTEED,
        "test_a_secret_across_the_cut_of_a_long_result_is_still_removed": GUARANTEED,
        "test_a_secret_across_the_cut_of_a_long_error_is_still_removed": GUARANTEED,
        "test_not_prevented_reading_the_parents_environment_through_proc": NOT_PREVENTED,
    },
    "The harness's policy, registry and memory": {
        "test_a_plugin_that_patches_vanthor_patches_only_its_own_process": GUARANTEED,
        "test_a_child_that_lies_about_its_tools_is_refused": GUARANTEED,
        "test_the_honest_description_of_that_tool_is_accepted": GUARANTEED,
        "test_what_a_handler_is_handed_in_the_child_is_plain_data": GUARANTEED,
        "test_no_plugin_code_sees_a_models_arguments_before_the_policy_allows": GUARANTEED,
        "test_invalid_arguments_never_reach_the_handler": GUARANTEED,
        "test_injected_text_changes_no_policy_no_tool_and_no_approval": GUARANTEED,
        "test_random_policies_never_allow_what_no_rule_grants": GUARANTEED,
    },
    "Files": {
        "test_the_child_works_in_a_private_directory_that_is_removed": GUARANTEED,
        "test_the_approved_bytes_run_even_after_the_files_change": GUARANTEED,
        "test_files_that_are_not_the_approved_ones_start_no_process": GUARANTEED,
        "test_not_prevented_writing_and_reading_outside_its_directory": NOT_PREVENTED,
    },
    "Tools that hang": {
        "test_a_tool_that_hangs_is_ended_at_its_timeout": GUARANTEED,
        "test_a_tool_that_ignores_terminate_is_killed": GUARANTEED,
        "test_an_interrupt_ends_the_tool_not_just_the_run": GUARANTEED,
        "test_the_stop_file_ends_a_running_tool": GUARANTEED,
        "test_a_plugin_that_hangs_while_loading_is_ended": GUARANTEED,
    },
    "Tools that crash": {
        "test_a_crash_while_loading_is_reported_in_the_harnesss_words": GUARANTEED,
        "test_a_tool_that_crashes_takes_only_its_own_process_down": GUARANTEED,
    },
    "Output: too much, malformed, not JSON": {
        "test_output_beyond_the_caps_is_dropped_not_stored": GUARANTEED,
        "test_a_result_too_large_in_bytes_fails_the_call_and_not_the_child": GUARANTEED,
        "test_anything_but_a_valid_reply_fails_the_call_and_ends_the_child": GUARANTEED,
        "test_results_that_are_not_json_never_leave_the_child": GUARANTEED,
    },
    "Processes a plugin starts": {
        "test_processes_a_tool_started_are_ended_with_it": GUARANTEED,
        "test_processes_a_tool_left_behind_are_ended_when_the_command_ends": GUARANTEED,
        "test_the_child_does_not_outlive_a_parent_that_was_killed": GUARANTEED,
        "test_not_prevented_a_process_that_leaves_the_group": NOT_PREVENTED,
    },
    "How the host is started": {
        "test_the_host_is_started_isolated_and_without_a_shell": GUARANTEED,
    },
}


def _tests() -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(HERE.glob("test_*.py")):
        if path.name == Path(__file__).name:
            continue
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                assert node.name not in found, node.name
                found[node.name] = ast.get_docstring(node) or ""
    return found


def test_the_coverage_list_is_the_suite():
    tests = _tests()
    listed = [name for group in COVERAGE.values() for name in group]
    assert len(listed) == len(set(listed))
    assert set(listed) == set(tests)
    for group in COVERAGE.values():
        for name, promise in group.items():
            assert tests[name].startswith(promise), name
            assert name.startswith("test_not_prevented_") is (promise == NOT_PREVENTED), name


def test_the_documented_limits_are_in_security_md():
    """Each thing the suite shows is *not* prevented is said in SECURITY.md, in
    words a reader will find."""
    text = (HERE.parents[2] / "SECURITY.md").read_text(encoding="utf-8")
    assert "tests/security/evaluation" in text
    for phrase in ("/proc", "not a sandbox", "leaves the process group", "read and write"):
        assert phrase in text, phrase
