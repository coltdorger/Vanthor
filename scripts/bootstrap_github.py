"""Bootstrap VANTHOR's GitHub project management from version-controlled data.

Creates (idempotently, where GitHub allows) the labels, the v0.1 milestone, the Sprint 001
issues from docs/project-management/sprint-001-issues.json and the
"VANTHOR — Mission Control" project with its custom fields. Issues already completed are
closed with a comment pointing at the commit that delivered them.

This is a development script, not part of the VANTHOR runtime. It shells out to the GitHub CLI
(`gh`), which must be signed in with the `repo` and `project` scopes:

    gh auth login -h github.com -p https -w -s project

Usage:
    uv run python scripts/bootstrap_github.py --dry-run
    uv run python scripts/bootstrap_github.py --commit <sha>

Project *views* can't be created through GitHub's API. See
docs/project-management/mission-control.md for the manual steps.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "docs" / "project-management" / "sprint-001-issues.json"
PROJECT_TITLE = "VANTHOR — Mission Control"
STATUSES = ["Backlog", "Ready", "In Progress", "Testing", "Review", "Blocked", "Done"]
SINGLE_SELECT_FIELDS: dict[str, list[str]] = {
    "Priority": ["P0", "P1", "P2", "P3"],
    "Subsystem": [
        "core",
        "gateway",
        "tools",
        "security",
        "context",
        "runtime",
        "observability",
        "config",
        "cli",
        "api",
        "testing",
        "docs",
        "architecture",
        "infrastructure",
        "project-management",
    ],
    "Sprint": ["Sprint 001 — Genesis", "Sprint 002"],
    "Complexity": ["Low", "Medium", "High"],
    "Estimate": ["XS", "S", "M", "L", "XL"],
    "Agent owner": ["claude", "codex", "cursor", "human"],
}
TEXT_FIELDS = ["Dependencies"]
DATE_FIELDS = ["Target date"]


class Gh:
    def __init__(self, repo: str, dry_run: bool) -> None:
        self.repo, self.dry_run = repo, dry_run

    def run(self, *args: str, mutate: bool = True) -> str:
        cmd = ["gh", *args]
        if self.dry_run:
            if mutate:
                print("DRY-RUN:", " ".join(cmd[:6]), "..." if len(cmd) > 6 else "")
            return ""
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603
        if result.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)} failed: {result.stderr.strip()}")
        return result.stdout

    def api(self, *args: str, mutate: bool = True) -> Any:
        out = self.run("api", *args, mutate=mutate)
        return json.loads(out) if out.strip() else None


def issue_body(issue: dict[str, Any]) -> str:
    deps = ", ".join(issue["dependencies"]) or "None"
    criteria = "\n".join(
        f"- [{'x' if issue['status'] == 'done' else ' '}] {c}" for c in issue["acceptance_criteria"]
    )
    return f"""## Objective
{issue["objective"]}

## Background
Sprint 001 — Genesis (FOUNDATION.md §16). Subsystem: `{issue["subsystem"]}`.

## Scope
As described in the objective; see ARCHITECTURE.md and the related ADRs.

## Acceptance criteria
{criteria}

## Dependencies
{deps}

## Testing requirements
{issue["testing"]}

## Definition of done
- [ ] Acceptance criteria verified
- [ ] Tests pass; ruff and mypy clean
- [ ] Docs/ADR updated where relevant
- [ ] Merged via PR (or the foundation commit)

**Priority:** {issue["priority"]} · **Estimated effort:** {issue["effort"]}
"""


def ensure_labels(gh: Gh, labels: dict[str, str]) -> None:
    existing = {
        item["name"] for item in gh.api(f"repos/{gh.repo}/labels?per_page=100", mutate=False) or []
    }
    for name, color in labels.items():
        if name not in existing:
            gh.run("label", "create", name, "--repo", gh.repo, "--color", color)


def ensure_milestone(gh: Gh, milestone: dict[str, str]) -> None:
    existing = gh.api(f"repos/{gh.repo}/milestones?state=all", mutate=False) or []
    if not any(m["title"] == milestone["title"] for m in existing):
        gh.api(
            f"repos/{gh.repo}/milestones",
            "-f",
            f"title={milestone['title']}",
            "-f",
            f"due_on={milestone['due_on']}",
            "-f",
            f"description={milestone['description']}",
        )


def ensure_issues(
    gh: Gh,
    issues: list[dict[str, Any]],
    milestone: str,
    commit: str | None,
) -> dict[str, str]:
    existing = json.loads(
        gh.run(
            "issue",
            "list",
            "--repo",
            gh.repo,
            "--state",
            "all",
            "--limit",
            "200",
            "--json",
            "title,url",
            mutate=False,
        )
        or "[]"
    )
    by_key = {i["title"].split(" — ")[0]: i["url"] for i in existing}
    urls: dict[str, str] = {}
    for issue in issues:
        if issue["key"] in by_key:
            urls[issue["key"]] = by_key[issue["key"]]
            continue
        args = [
            "issue",
            "create",
            "--repo",
            gh.repo,
            "--title",
            issue["title"],
            "--body",
            issue_body(issue),
            "--milestone",
            milestone,
        ]
        for label in issue["labels"]:
            args += ["--label", label]
        url = gh.run(*args).strip() or f"<{issue['key']}>"
        urls[issue["key"]] = url
        if issue["status"] == "done" and commit:
            gh.run(
                "issue",
                "close",
                url,
                "--repo",
                gh.repo,
                "--reason",
                "completed",
                "--comment",
                f"Delivered in {commit}. Acceptance criteria verified; see "
                "docs/devlogs/2026-11-24.md for the test output.",
            )
    return urls


def ensure_project(gh: Gh, owner: str, issues: list[dict[str, Any]], urls: dict[str, str]) -> None:
    projects = json.loads(
        gh.run("project", "list", "--owner", owner, "--format", "json", mutate=False)
        or '{"projects": []}'
    )
    project = next((p for p in projects["projects"] if p["title"] == PROJECT_TITLE), None)
    if project is None:
        created = gh.run(
            "project", "create", "--owner", owner, "--title", PROJECT_TITLE, "--format", "json"
        )
        project = json.loads(created) if created else {"number": 0, "id": "<project>"}
    number = str(project["number"])
    if not gh.dry_run:
        gh.run("project", "link", number, "--owner", owner, "--repo", gh.repo)

    fields_raw = (
        gh.run("project", "field-list", number, "--owner", owner, "--format", "json", mutate=False)
        if not gh.dry_run
        else '{"fields": []}'
    )
    fields = {f["name"]: f for f in json.loads(fields_raw)["fields"]}
    for name, options in SINGLE_SELECT_FIELDS.items():
        if name not in fields:
            gh.run(
                "project",
                "field-create",
                number,
                "--owner",
                owner,
                "--name",
                name,
                "--data-type",
                "SINGLE_SELECT",
                "--single-select-options",
                ",".join(options),
            )
    for name in TEXT_FIELDS:
        if name not in fields:
            gh.run(
                "project",
                "field-create",
                number,
                "--owner",
                owner,
                "--name",
                name,
                "--data-type",
                "TEXT",
            )
    for name in DATE_FIELDS:
        if name not in fields:
            gh.run(
                "project",
                "field-create",
                number,
                "--owner",
                owner,
                "--name",
                name,
                "--data-type",
                "DATE",
            )

    status = fields.get("Status")
    if status is not None:
        options = ", ".join(f'{{name: "{s}", color: GRAY, description: ""}}' for s in STATUSES)
        query = (
            f'mutation {{ updateProjectV2Field(input: {{fieldId: "{status["id"]}", '
            f"singleSelectOptions: [{options}]}}) {{ clientMutationId }} }}"
        )
        try:
            gh.api("graphql", "-f", f"query={query}")
        except RuntimeError as exc:
            print(
                f"warning: couldn't set Status options automatically ({exc}); "
                "set them manually (see mission-control.md)",
                file=sys.stderr,
            )

    for issue in issues:
        gh.run("project", "item-add", number, "--owner", owner, "--url", urls[issue["key"]])
    print(f"Project #{number} ready. Set field values and create views per mission-control.md.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default="coltdorger/vanthor")
    parser.add_argument("--owner", default="coltdorger")
    parser.add_argument("--commit", help="SHA that delivered the completed issues")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-project", action="store_true")
    args = parser.parse_args()

    if shutil.which("gh") is None:
        print("error: GitHub CLI (gh) is not installed", file=sys.stderr)
        return 2
    data = json.loads(DATA.read_text(encoding="utf-8"))
    gh = Gh(args.repo, args.dry_run)
    ensure_labels(gh, data["labels"])
    ensure_milestone(gh, data["milestone"])
    urls = ensure_issues(gh, data["issues"], data["milestone"]["title"], args.commit)
    if not args.skip_project:
        ensure_project(gh, args.owner, data["issues"], urls)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
