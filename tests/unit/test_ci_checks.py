"""The checks CI runs include the ones Phase 1 found missing.

Review finding R6 and repair B07: twelve type errors that only a Windows
type check shows sat in ``src/`` unnoticed, because CI type-checked for
Linux only and Windows ran the tests and nothing else. Both jobs check now,
and this holds them to it: a step that is deleted from the workflow fails
here, on the platform where the deletion would not have been felt.
"""

from __future__ import annotations

from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def _runs(job: str) -> list[str]:
    """The commands of the ``run:`` steps of one job, in order."""
    text = WORKFLOW.read_text(encoding="utf-8")
    body = text.split(f"\n  {job}:\n", 1)[1]
    # The next job starts at the next line indented by exactly two spaces.
    lines: list[str] = []
    for line in body.splitlines():
        if line.startswith("  ") and not line.startswith("   ") and line.strip():
            break
        lines.append(line.strip())
    return [
        line.split("run:", 1)[1].strip()
        for line in lines
        if line.startswith(("run:", "- run:")) and line.split("run:", 1)[1].strip() != "|"
    ]


def test_the_linux_job_type_checks_for_linux_and_for_windows():
    runs = _runs("quality")
    assert "uv run mypy" in runs
    assert "uv run mypy --platform win32" in runs
    # Before the tests: a type error is the cheaper thing to be told first.
    tests = next(index for index, run in enumerate(runs) if run.startswith("uv run pytest"))
    assert runs.index("uv run mypy --platform win32") < tests


def test_the_windows_job_type_checks_natively_before_it_runs_the_suite():
    runs = _runs("windows-smoke")
    assert "uv run mypy" in runs
    tests = next(index for index, run in enumerate(runs) if run.startswith("uv run pytest"))
    assert runs.index("uv run mypy") < tests


def test_no_type_check_is_told_to_ignore_what_it_finds():
    """B07 was to be done "without broad ignores": the two files it changed
    carry no ``type: ignore`` and no per-module switch-off."""
    root = WORKFLOW.parents[2]
    for name in ("host_child.py", "host_process.py"):
        source = (root / "src" / "vanthor" / "plugins" / name).read_text(encoding="utf-8")
        assert "type: ignore" not in source, name
    config = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert "ignore_errors" not in config and "[[tool.mypy.overrides]]" not in config
