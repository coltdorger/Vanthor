"""The runtime writes its security decisions to the audit log (ADR-0018)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from tests.conftest import Harness
from vanthor.core.errors import StorageError
from vanthor.core.messages import ToolCall
from vanthor.gateway.mock import ArithmeticMockProvider, ScriptedMockProvider, final, tool_use
from vanthor.memory import AuditEntry, AuditRecord, Scope, SQLiteSecurityStore
from vanthor.runtime.state import ExecutionState
from vanthor.security.policy import (
    AllowlistPolicy,
    ApprovalRequest,
    ApprovalResponse,
    Decision,
    PolicyDecision,
    PolicyRequest,
)
from vanthor.tools.base import RiskLevel, Tool, ToolContext
from vanthor.tools.registry import ToolRegistry

SCOPE = Scope(user_id="local", workspace_id="personal")


class _NoArgs(BaseModel):
    pass


class _Secret(BaseModel):
    secret: str


@pytest.fixture
def audit(tmp_path: Path) -> SQLiteSecurityStore:
    return SQLiteSecurityStore(tmp_path / "vanthor.db")


class Say:
    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.requests: list[ApprovalRequest] = []

    async def request(self, request: ApprovalRequest) -> object:
        self.requests.append(request)
        return self.answer


def probe(ran: list[object], **kwargs: object) -> Tool:
    return Tool(
        name="probe",
        description="d",
        args_model=_NoArgs,
        handler=lambda args, ctx: ran.append(ctx) or "done",
        **kwargs,  # type: ignore[arg-type]
    )


def call_probe() -> ScriptedMockProvider:
    return ScriptedMockProvider([tool_use(ToolCall(id="c1", name="probe")), final("ok")])


def records(audit: SQLiteSecurityStore) -> list[AuditRecord]:
    return list(audit.list_records(SCOPE))


def test_an_allowed_call_is_recorded_before_it_runs(audit):
    order: list[str] = []
    real_append = audit.append

    def append(scope: Scope, entry: AuditEntry) -> AuditRecord:
        order.append(f"audit:{entry.type}")
        return real_append(scope, entry)

    audit.append = append  # type: ignore[method-assign]
    tool = Tool(
        name="probe",
        description="d",
        args_model=_NoArgs,
        handler=lambda args, ctx: order.append("tool") or "done",
    )
    h = Harness(
        call_probe(), registry=ToolRegistry([tool]), policy=AllowlistPolicy(["probe"]), audit=audit
    )
    execution = h.run()
    assert execution.succeeded and order == ["audit:policy.allowed", "tool"]
    (record,) = records(audit)
    assert record.type == "policy.allowed" and record.actor == "runtime"
    assert record.execution_id == execution.id
    assert record.data == {
        "tool": "probe",
        "plugin": None,
        "risk": "read_only",
        "tool_call_id": "c1",
        "arguments_sha256": hashlib.sha256(b"{}").hexdigest(),
        "capabilities": [],
    }
    assert audit.verify(SCOPE).ok


def test_the_demo_run_leaves_one_record_and_no_arguments(audit, tmp_path):
    h = Harness(ArithmeticMockProvider(), audit=audit)
    assert h.run().result == "The result is 425."
    (record,) = records(audit)
    assert record.data["tool"] == "calculator"
    from vanthor.memory.audit import canonical_json
    from vanthor.tools.builtin import calculator_tool

    arguments = calculator_tool.args_model.model_validate(
        {"operation": "multiply", "a": 25, "b": 17}
    ).model_dump(mode="json")
    expected = hashlib.sha256(canonical_json(arguments).encode()).hexdigest()
    # A digest: enough to confirm what the arguments were, not to read them.
    assert record.data["arguments_sha256"] == expected
    assert b"multiply" not in audit.path.read_bytes()


def test_arguments_and_results_never_reach_the_log(audit, tmp_path):
    marker = "s3cr3t-audit-marker"
    tool = Tool(
        name="probe",
        description="d",
        args_model=_Secret,
        handler=lambda args, ctx: f"result-{marker}",
    )
    provider = ScriptedMockProvider(
        [tool_use(ToolCall(id="c1", name="probe", arguments={"secret": marker})), final("ok")]
    )
    h = Harness(
        provider, registry=ToolRegistry([tool]), policy=AllowlistPolicy(["probe"]), audit=audit
    )
    assert h.run(f"objective {marker}").succeeded
    assert len(records(audit)) == 1
    assert marker.encode() not in audit.path.read_bytes()


def test_a_denial_and_an_unknown_tool_are_recorded(audit):
    provider = ScriptedMockProvider(
        [
            tool_use(
                ToolCall(
                    id="c1", name="calculator", arguments={"operation": "add", "a": 1, "b": 1}
                ),
                ToolCall(id="c2", name="shell" + "x" * 100, arguments={"command": "rm -rf /"}),
                ToolCall(id="c3", name="calculator", arguments={"operation": "add", "a": "one"}),
            ),
            final("ok"),
        ]
    )
    h = Harness(provider, policy=AllowlistPolicy(), audit=audit)
    assert h.run().succeeded
    denied, rejected = records(audit)  # invalid arguments are a model error, not a security event
    assert denied.type == "policy.denied" and denied.data["tool"] == "calculator"
    assert denied.data["reason"] == "tool 'calculator' is not granted by policy"
    assert rejected.type == "tool.rejected"
    assert rejected.data == {"code": "unknown_tool", "tool": ("shell" + "x" * 100)[:64]}
    assert b"rm -rf" not in audit.path.read_bytes()


@pytest.mark.parametrize(
    ("answer", "type_", "method", "ran"),
    [
        (True, "approval.granted", "unspecified", True),
        (False, "approval.declined", "unspecified", False),
        (ApprovalResponse(True, "interactive"), "approval.granted", "interactive", True),
        (ApprovalResponse(False, "non_interactive"), "approval.declined", "non_interactive", False),
        (ApprovalResponse("yes", "interactive"), "approval.declined", "interactive", False),  # type: ignore[arg-type]
        ("yes", "approval.declined", "unspecified", False),
    ],
)
def test_every_approval_decision_is_recorded_with_how_it_was_made(
    audit, answer, type_, method, ran
):
    done: list[object] = []
    approver = Say(answer)
    h = Harness(
        call_probe(),
        registry=ToolRegistry([probe(done, requires_approval=True, risk=RiskLevel.LOCAL_WRITE)]),
        policy=AllowlistPolicy(["probe"]),
        approver=approver,  # type: ignore[arg-type]
        audit=audit,
    )
    execution = h.run()
    assert execution.succeeded and bool(done) is ran
    (record,) = records(audit)
    assert record.type == type_ and record.data["method"] == method
    assert record.data["tool"] == "probe" and record.data["risk"] == "local_write"
    resolved = next(e for e in h.sink.events if e.type.value == "approval.resolved")
    assert resolved.data == {"tool_call_id": "c1", "approved": ran, "method": method}
    # The approver was told what it is being asked about.
    assert approver.requests[0].risk == "local_write" and approver.requests[0].plugin is None


def test_a_broken_approver_is_recorded_as_declined(audit):
    class Broken:
        async def request(self, request: ApprovalRequest) -> bool:
            raise RuntimeError("channel down")

    done: list[object] = []
    h = Harness(
        call_probe(),
        registry=ToolRegistry([probe(done, requires_approval=True)]),
        policy=AllowlistPolicy(["probe"]),
        approver=Broken(),
        audit=audit,
    )
    h.run()
    assert done == [] and [r.type for r in records(audit)] == ["approval.declined"]


def test_capabilities_reach_the_tool_only_through_the_policy_decision(audit):
    class Granting:
        def evaluate(self, request: PolicyRequest) -> PolicyDecision:
            return PolicyDecision(Decision.ALLOW, "yes", frozenset({"network"}))

    for requires_approval in (False, True):
        done: list[ToolContext] = []
        h = Harness(
            call_probe(),
            registry=ToolRegistry([probe(done, requires_approval=requires_approval)]),  # type: ignore[arg-type]
            policy=Granting(),
            approver=Say(True),  # type: ignore[arg-type]
            audit=audit,
        )
        h.run()
        assert done[0].capabilities == frozenset({"network"})
    assert records(audit)[0].data["capabilities"] == ["network"]
    # Without a grant a tool is handed none.
    done = []
    Harness(
        call_probe(),
        registry=ToolRegistry([probe(done)]),
        policy=AllowlistPolicy(["probe"]),  # type: ignore[arg-type]
    ).run()
    assert done[0].capabilities == frozenset()


# ---------------------------------------------------------------- failing closed
class BrokenLog:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def append(self, scope: Scope, entry: AuditEntry) -> AuditRecord:
        raise self.error

    def list_records(self, scope: Scope, **kwargs: object) -> tuple[AuditRecord, ...]:
        return ()

    def verify(self, scope: Scope) -> object:
        raise NotImplementedError


@pytest.mark.parametrize("requires_approval", [False, True])
@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (StorageError("the disk is full"), "the disk is full"),
        (RuntimeError("boom"), "RuntimeError"),
    ],
)
def test_a_call_that_cannot_be_recorded_is_not_run(requires_approval, error, shown):
    done: list[object] = []
    h = Harness(
        call_probe(),
        registry=ToolRegistry([probe(done, requires_approval=requires_approval)]),
        policy=AllowlistPolicy(["probe"]),
        approver=Say(True),  # type: ignore[arg-type]
        audit=BrokenLog(error),  # type: ignore[arg-type]
    )
    execution = h.run()
    assert done == []
    # The run goes on: the model is told, like for any other refused call.
    assert execution.state is ExecutionState.COMPLETED
    result = execution.messages[2].tool_results[0]
    assert result.is_error and json.loads(result.content)["error"]["code"] == "audit_unavailable"
    failed = [e for e in h.sink.events if e.type.value == "audit.failed"]
    assert len(failed) == 1 and failed[0].data["error"] == shown
    assert not any(e.type.value in {"tool.completed", "policy.allowed"} for e in h.sink.events)


def test_a_denial_stays_a_denial_when_it_cannot_be_recorded():
    h = Harness(
        ArithmeticMockProvider(),
        policy=AllowlistPolicy(),
        audit=BrokenLog(StorageError("down")),  # type: ignore[arg-type]
    )
    execution = h.run()
    result = execution.messages[2].tool_results[0]
    assert result.is_error and "permission_denied" in result.content


def test_a_scope_the_log_cannot_use_fails_closed(audit):
    done: list[object] = []
    h = Harness(
        call_probe(),
        registry=ToolRegistry([probe(done)]),
        policy=AllowlistPolicy(["probe"]),
        audit=audit,
    )
    execution = h.run(user_id="alice' OR '1'='1")
    assert done == [] and "audit_unavailable" in execution.messages[2].tool_results[0].content
    assert records(audit) == []


def test_without_a_log_nothing_changes():
    h = Harness(ArithmeticMockProvider())
    assert h.run().result == "The result is 425."
    assert not any(e.type.value == "audit.failed" for e in h.sink.events)


def test_the_console_shows_an_audit_failure():
    from vanthor.observability.events import Event, EventType, render

    line = render(
        Event(
            type=EventType.AUDIT_FAILED,
            execution_id="e",
            sequence=0,
            data={"record": "policy.allowed", "error": "the disk\x1b[2J is full"},
        )
    )
    assert line == "[AUDIT] Could not record policy.allowed: the disk [2J is full"
