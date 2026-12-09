"""What a named chain must never become (ADR-0024, section 13, slice 3).

* **A chain is hosted, whatever its routes are.** Decision 5 of ADR-0022
  ("yes, sandbox repo only") holds for it as for the unnamed router
  (decision 97 there): a chain made of nothing but the mock provider is
  still refused for a repository that is not the sandbox. A fallback is
  exactly the thing that could quietly be somewhere else.
* **The router keeps no state.** No call can change what the next call does.
* **The route label decides nothing.** It is read where usage is counted
  and shown, and nowhere a run, a budget or a policy is decided.

Not here, because it does not exist yet: a chain refused by a local-only
workspace. That mark is built with the assistant (slice 4, section 9.4),
and its test belongs to that slice.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from tests.forge_helpers import FORGE_SCOPE
from tests.security.test_forge_run_gate import _claimed_planner, _marked, settings_for
from vanthor.cli import forge_run
from vanthor.gateway.factory import build_provider
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.gateway.routing import RoutingProvider

SRC = Path(__file__).resolve().parents[2] / "src" / "vanthor"


def test_a_chain_is_hosted_for_decision_5_even_when_every_route_is_local(tmp_path):
    db, store, assignment, claim = _claimed_planner(tmp_path)
    routes = tmp_path / "routes.json"
    routes.write_text(
        json.dumps({"chains": {"work": [{"provider": "mock"}], "chat": [{"provider": "mock"}]}}),
        encoding="utf-8",
    )
    stored = store.get_repo(FORGE_SCOPE, "sandbox")
    assert stored is not None and assignment.approval is not None
    on = {"VANTHOR_FORGE_RUNS": "1", "VANTHOR_ROUTES_FILE": str(routes)}

    def refusal(settings, provider: str | None, repo, approval) -> str:
        agent = claim.agent.model_copy(
            update={"config": claim.agent.config.model_copy(update={"provider": provider})}
        )
        return forge_run.provider_refusal(settings, agent, repo, approval)

    # The chain really is made of the mock provider alone.
    chain = build_provider(settings_for(db, VANTHOR_PROVIDER="route_work", **on).provider_config())
    assert isinstance(chain, RoutingProvider)
    assert all(isinstance(route.provider, ArithmeticMockProvider) for route in chain.routes)

    cases = [
        # Stored with the agent, and as the worker's own provider.
        (settings_for(db, **on), "route_work"),
        (settings_for(db, **on), "route_chat"),
        (settings_for(db, VANTHOR_PROVIDER="route_work", **on), None),
    ]
    for settings, provider in cases:
        # Not the sandbox: refused, at both gates.
        for approval in (assignment.approval, None):
            why = refusal(settings, provider, stored, approval)
            assert "decision 5" in why and "is not marked as the sandbox" in why
            assert "VANTHOR_" not in why  # there is no setting for it
        # The sandbox, approved as the sandbox: allowed, as every provider is there.
        repo, approval = _marked(stored, assignment.approval, now=True, approved=True)
        assert refusal(settings, provider, repo, approval) == ""
        # Marked after the approval: an assignment under way is not widened.
        repo, approval = _marked(stored, assignment.approval, now=True, approved=False)
        assert "was not when this assignment was approved" in refusal(
            settings, provider, repo, approval
        )
    # The same mock provider, named directly, is local. The chain is what is judged.
    assert refusal(settings_for(db, **on), "mock", stored, assignment.approval) == ""


def test_provider_refusal_has_no_branch_for_a_chain():
    """The function changes only with a founder's decision. This slice did
    not touch it: a chain is hosted because it is not one of the two names
    that are local, and for no other reason."""
    source = (SRC / "cli" / "forge_run.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    (function,) = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "provider_refusal"
    ]
    code = "\n".join(
        ast.unparse(node)
        for node in function.body[1:]  # without the docstring
    )
    assert "route_" not in code and "chain" not in code
    literals = {
        node.value
        for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert {"mock", "ollama"} <= literals and "router" not in literals


def test_the_router_keeps_no_state_between_calls():
    """ADR-0012's design, kept by ADR-0024 (13.3): no circuit breaker, no
    memory of which host failed. Only ``__init__`` assigns to ``self``, no
    method declares a global, and the module holds no mutable container."""
    tree = ast.parse((SRC / "gateway" / "routing.py").read_text(encoding="utf-8"))
    (router,) = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "RoutingProvider"
    ]
    for method in router.body:
        if not isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(method):
            assert not isinstance(node, ast.Global | ast.Nonlocal), method.name
            targets: list[ast.expr] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, ast.AugAssign | ast.AnnAssign):
                targets = [node.target]
            for target in targets:
                for part in ast.walk(target):
                    if (
                        isinstance(part, ast.Attribute)
                        and isinstance(part.value, ast.Name)
                        and part.value.id == "self"
                    ):
                        assert method.name == "__init__", (method.name, part.attr)
    for node in tree.body:
        if isinstance(node, ast.Assign | ast.AnnAssign):
            value = node.value
            assert not isinstance(
                value, ast.Dict | ast.List | ast.Set | ast.DictComp | ast.ListComp | ast.SetComp
            ), ast.unparse(node)


def test_the_route_label_is_read_only_where_usage_is_counted_and_shown():
    """A label is text for a report. If a file that decides something (a
    policy, a budget's reservation, the queue, Forge) began to read it,
    this fails and that file needs a reason in the ADR."""
    reads = re.compile(r"\.route\b(?!_)")
    found = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if any(
            reads.search(line) and not line.lstrip().startswith("#")
            for line in path.read_text(encoding="utf-8").splitlines()
        )
    }
    assert found == {
        "core/errors.py",  # the attribute of a ProviderError (the router stamps by keyword)
        "gateway/streaming.py",  # carried from the first event to the response
        "gateway/accounting.py",  # kept on a ledger entry
        "runtime/agent.py",  # handed to accounting, and to the usage line
        "memory/sqlite_usage.py",  # stored, and read for the report
        "cli/budget.py",  # printed by `vanthor usage --by route`
        "cli/status.py",  # printed by `vanthor status` (ADR-0024, decision 56)
    }
    # In the store it is in one INSERT and one report, and in no statement
    # that reserves, settles a run's charge or reads a budget.
    usage = (SRC / "memory" / "sqlite_usage.py").read_text(encoding="utf-8")
    statements = re.findall(r"^(_SQL_[A-Z_]+) = \(\n((?:    .*\n)+?)\)", usage, flags=re.M)
    naming = sorted(name for name, body in statements if "route" in body)
    # Since slice 6 one more report: the labelled lines, counted for the
    # runs that moved on within a chain (decision 56). A SELECT of counts.
    assert naming == ["_SQL_INSERT_MODEL", "_SQL_ROUTES_SINCE", "_SQL_ROUTE_LINES_SINCE"]
    assert usage.count("_SQL_ROUTE_LINES_SINCE") == 2  # defined, and read once
