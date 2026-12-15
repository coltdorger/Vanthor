"""End-to-end runtime behavior with deterministic providers (VAN-022..025)."""

import asyncio
import json

import pytest
from pydantic import BaseModel

from tests.conftest import Harness, run
from tests.contract import fake_ollama
from tests.contract.fake_http import ScriptedHttpServer
from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, Role, ToolCall
from vanthor.gateway.mock import ArithmeticMockProvider, ScriptedMockProvider, final, tool_use
from vanthor.gateway.ollama import OllamaProvider
from vanthor.gateway.provider import ModelRequest, ModelResponse, StopReason
from vanthor.observability.events import EventType as E
from vanthor.runtime.execution import CancellationToken, ExecutionLimits
from vanthor.runtime.state import ExecutionState as S
from vanthor.security.policy import AllowlistPolicy, ApprovalRequest
from vanthor.security.secrets import redactor
from vanthor.tools.base import Tool
from vanthor.tools.builtin import builtin_registry

CALC = {"operation": "multiply", "a": 25, "b": 17}


def calc_call(call_id: str = "c1", **args: object) -> ToolCall:
    return ToolCall(id=call_id, name="calculator", arguments=args or CALC)


def test_known_credential_stops_an_embedded_run_before_retrieval_or_provider():
    secret = "syntheticSecretABCXYZ"
    provider = ScriptedMockProvider([final("unexpected")])

    class Unused:
        def retrieve(self, scope, query):
            pytest.fail("the rejected objective reached retrieval")

    h = Harness(provider, knowledge=Unused(), clean_context=redactor([secret]))
    execution = h.run("please use " + secret)
    assert execution.state is S.FAILED and execution.error_code == "credential_in_prompt"
    assert not provider.requests and not execution.session_saved
    assert secret not in repr(h.sink.events)
    assert secret not in execution.objective


# ------------------------------------------------------------------ happy path
def test_model_tool_model_cycle():
    h = Harness(ArithmeticMockProvider())
    ex = h.run("Calculate 25 multiplied by 17")

    assert ex.state is S.COMPLETED
    assert ex.result == "The result is 425."
    assert (ex.iterations, ex.tool_calls) == (2, 1)
    assert [m.role for m in ex.messages] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
    assert json.loads(ex.messages[2].tool_results[0].content)["result"] == 425
    assert h.sink.types() == [
        E.EXECUTION_CREATED,
        E.STATE_CHANGED,  # created -> running
        E.MODEL_INVOKED,
        E.MODEL_RESPONDED,
        E.STATE_CHANGED,  # running -> awaiting_tool
        E.TOOL_REQUESTED,
        E.TOOL_VALIDATED,
        E.POLICY_ALLOWED,
        E.TOOL_COMPLETED,
        E.CONTEXT_APPENDED,
        E.STATE_CHANGED,  # awaiting_tool -> running
        E.MODEL_INVOKED,
        E.MODEL_RESPONDED,
        E.STATE_CHANGED,  # running -> completed
        E.USAGE_REPORTED,
        E.EXECUTION_COMPLETED,
    ]


def test_events_are_sequenced_and_scoped_to_the_execution():
    h = Harness(ArithmeticMockProvider())
    ex = h.run()
    assert [e.sequence for e in h.sink.events] == list(range(len(h.sink.events)))
    assert {e.execution_id for e in h.sink.events} == {ex.id}


def test_usage_is_accumulated():
    ex = Harness(ArithmeticMockProvider()).run()
    assert ex.usage.input_tokens > 0 and ex.usage.output_tokens > 0


def test_model_sees_only_exposed_tools():
    provider = ScriptedMockProvider([final("done")])
    Harness(provider).run("hi", tools=frozenset())
    assert provider.requests[0].tools == ()


def test_multiple_tool_calls_in_one_turn():
    provider = ScriptedMockProvider(
        [tool_use(calc_call("a"), calc_call("b", operation="add", a=1, b=1)), final("both done")]
    )
    ex = Harness(provider).run()
    assert ex.state is S.COMPLETED and ex.tool_calls == 2
    results = ex.messages[2].tool_results
    assert [json.loads(r.content)["result"] for r in results] == [425, 2]


# ------------------------------------------------------------------ rejections (recoverable)
def test_denied_tool_is_not_executed():
    calls: list[object] = []

    class Args(BaseModel):
        pass

    spy = Tool(name="calculator", description="spy", args_model=Args, handler=calls.append)
    from vanthor.tools.registry import ToolRegistry

    h = Harness(
        ScriptedMockProvider([tool_use(ToolCall(id="c1", name="calculator")), final("ok")]),
        registry=ToolRegistry([spy]),
        policy=AllowlistPolicy([]),
    )
    ex = h.run()
    assert calls == []  # the handler never ran
    assert ex.state is S.COMPLETED
    result = ex.messages[2].tool_results[0]
    assert result.is_error and "permission_denied" in result.content
    assert E.POLICY_DENIED in h.sink.types()
    assert E.TOOL_COMPLETED not in h.sink.types()


def test_denied_calculator_with_arithmetic_mock():
    ex = Harness(ArithmeticMockProvider(), policy=AllowlistPolicy()).run()
    assert ex.state is S.COMPLETED
    assert ex.result is not None and "could not complete" in ex.result


def test_invalid_arguments_are_rejected_before_policy():
    h = Harness(ScriptedMockProvider([tool_use(calc_call(a="lots")), final("ok")]))
    ex = h.run()
    result = ex.messages[2].tool_results[0]
    assert result.is_error and "invalid_arguments" in result.content
    assert E.TOOL_REJECTED in h.sink.types()
    assert E.POLICY_ALLOWED not in h.sink.types()


def test_unknown_tool_is_handled_safely():
    call = ToolCall(id="c1", name="shell", arguments={"command": "rm -rf /"})
    h = Harness(ScriptedMockProvider([tool_use(call), final("ok")]))
    ex = h.run()
    assert ex.state is S.COMPLETED
    result = ex.messages[2].tool_results[0]
    assert result.is_error and "unknown_tool" in result.content


def test_duplicate_tool_call_ids_execute_once():
    provider = ScriptedMockProvider([tool_use(calc_call("same"), calc_call("same")), final("ok")])
    h = Harness(provider)
    ex = h.run()
    first, second = ex.messages[2].tool_results
    assert not first.is_error
    assert second.is_error and "duplicate_tool_call" in second.content
    assert h.sink.types().count(E.TOOL_COMPLETED) == 1


def test_tool_errors_are_returned_to_the_model():
    provider = ScriptedMockProvider([tool_use(calc_call(operation="divide", a=1, b=0)), final("x")])
    ex = Harness(provider).run()
    result = ex.messages[2].tool_results[0]
    assert result.is_error and "division by zero" in result.content


# ------------------------------------------------------------------ approvals
class RecordingApprover:
    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.requests: list[ApprovalRequest] = []

    async def request(self, request: ApprovalRequest) -> bool:
        self.requests.append(request)
        return self.answer


@pytest.mark.parametrize("approved", [True, False])
def test_approval_flow(approved):
    approver = RecordingApprover(approved)
    h = Harness(
        ScriptedMockProvider([tool_use(calc_call()), final("ok")]),
        policy=AllowlistPolicy(["calculator"], approval_required=["calculator"]),
        approver=approver,
    )
    ex = h.run()
    assert len(approver.requests) == 1
    assert approver.requests[0].arguments == CALC
    result = ex.messages[2].tool_results[0]
    assert result.is_error is (not approved)
    states = [e.data["to"] for e in h.sink.events if e.type is E.STATE_CHANGED]
    assert "awaiting_approval" in states


def test_approval_required_defaults_to_declined():
    h = Harness(
        ScriptedMockProvider([tool_use(calc_call()), final("ok")]),
        policy=AllowlistPolicy(["calculator"], approval_required=["calculator"]),
    )
    ex = h.run()
    assert "approval_declined" in ex.messages[2].tool_results[0].content


# ------------------------------------------------------------------ limits (terminal)
def test_max_iterations_enforced():
    provider = ScriptedMockProvider(
        [tool_use(calc_call(f"c{i}")) for i in range(100)], repeat_last=False
    )
    h = Harness(provider, limits=ExecutionLimits(max_iterations=3))
    ex = h.run()
    assert ex.state is S.BUDGET_EXHAUSTED
    assert ex.error_code == "max_iterations"
    assert ex.iterations == 3 and len(provider.requests) == 3
    assert E.LIMIT_REACHED in h.sink.types()
    assert h.sink.types()[-1] is E.EXECUTION_FAILED


def test_max_tool_calls_enforced():
    provider = ScriptedMockProvider([tool_use(*(calc_call(f"c{i}") for i in range(5)))])
    ex = Harness(provider, limits=ExecutionLimits(max_tool_calls=2)).run()
    assert ex.state is S.BUDGET_EXHAUSTED and ex.error_code == "max_tool_calls"
    assert ex.tool_calls == 2


def test_token_budget_enforced():
    ex = Harness(ArithmeticMockProvider(), limits=ExecutionLimits(max_total_tokens=10)).run()
    assert ex.state is S.BUDGET_EXHAUSTED and ex.error_code == "max_total_tokens"


def test_execution_timeout():
    class SlowProvider:
        name = "slow"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            await asyncio.sleep(5)
            raise AssertionError("unreachable")

    ex = Harness(SlowProvider(), limits=ExecutionLimits(timeout_seconds=0.05)).run()
    assert ex.state is S.TIMED_OUT and ex.error_code == "timeout"
    assert ex.finished_at is not None


def test_cooperative_cancellation():
    token = CancellationToken()
    token.cancel("operator stop")
    ex = Harness(ArithmeticMockProvider()).run(cancel=token)
    assert ex.state is S.CANCELLED and ex.error_message == "operator stop"
    assert ex.iterations == 0


def test_cancellation_between_steps():
    token = CancellationToken()

    class CancellingProvider:
        name = "cancelling"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            token.cancel()
            return tool_use(calc_call())

    ex = Harness(CancellingProvider()).run(cancel=token)
    assert ex.state is S.CANCELLED
    assert ex.tool_calls == 0  # cancelled before the tool ran


def test_task_cancellation_marks_execution_cancelled():
    started = asyncio.Event()

    class HangingProvider:
        name = "hanging"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            started.set()
            await asyncio.sleep(60)
            raise AssertionError("unreachable")

    h = Harness(HangingProvider())

    async def scenario():
        task = asyncio.create_task(h.runtime.run("x"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert h.sink.events[-1].data["state"] == "cancelled"


# ------------------------------------------------------------------ provider failures
def test_non_retryable_provider_error_fails():
    h = Harness(ScriptedMockProvider([ProviderError("outage")]))
    ex = h.run()
    assert ex.state is S.FAILED and ex.error_code == "provider_error"
    assert E.MODEL_RETRY not in h.sink.types()


def test_retryable_provider_error_is_retried():
    provider = ScriptedMockProvider([ProviderError("blip", retryable=True), final("recovered")])
    h = Harness(provider)
    ex = h.run("x")
    assert ex.state is S.COMPLETED and ex.result == "recovered"
    assert h.sink.types().count(E.MODEL_RETRY) == 1


def test_retries_are_bounded():
    errors = [ProviderError("blip", retryable=True)] * 5
    provider = ScriptedMockProvider(errors)
    ex = Harness(provider, limits=ExecutionLimits(max_provider_retries=2)).run("x")
    assert ex.state is S.FAILED
    assert len(provider.requests) == 3


def test_adapter_raised_invalid_response_keeps_its_own_code():
    provider = ScriptedMockProvider([InvalidModelResponse("the reply was not JSON"), final("x")])
    h = Harness(provider)
    ex = h.run("x")
    assert ex.state is S.FAILED
    assert (ex.error_code, ex.error_message) == ("invalid_model_response", "the reply was not JSON")
    # Not retried: the second scripted step is never requested.
    assert len(provider.requests) == 1 and E.MODEL_RETRY not in h.sink.types()


def test_empty_final_response_is_invalid():
    response = ModelResponse(message=Message.assistant(text="  "), stop_reason=StopReason.END_TURN)
    ex = Harness(ScriptedMockProvider([response])).run("x")
    assert ex.state is S.FAILED and ex.error_code == "invalid_model_response"


def test_tool_use_without_calls_is_invalid():
    response = ModelResponse(message=Message.assistant(text="hmm"), stop_reason=StopReason.TOOL_USE)
    ex = Harness(ScriptedMockProvider([response])).run("x")
    assert ex.state is S.FAILED and ex.error_code == "invalid_model_response"


def test_non_model_response_is_invalid():
    class BrokenProvider:
        name = "broken"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            return {"text": "not a response"}  # type: ignore[return-value]

    ex = Harness(BrokenProvider()).run("x")
    assert ex.state is S.FAILED and ex.error_code == "invalid_model_response"


def test_empty_objective_rejected():
    with pytest.raises(ValueError, match="objective"):
        Harness(ArithmeticMockProvider()).run("   ")


def test_sink_failures_do_not_break_execution():
    class ExplodingSink:
        def handle(self, event):
            raise RuntimeError("sink down")

    h = Harness(ArithmeticMockProvider())
    h.runtime.events.add(ExplodingSink())
    ex = h.run()
    assert ex.state is S.COMPLETED
    assert h.runtime.events.sink_errors > 0


def test_runtime_is_independent_of_registry_contents():
    registry = builtin_registry()
    provider = ScriptedMockProvider([final("no tools needed")])
    ex = Harness(provider, registry=registry).run("hello")
    assert ex.state is S.COMPLETED


# ------------------------------------------------------------------ review fixes
def test_unexpected_provider_exception_fails_the_run_instead_of_raising():
    class BrokenAdapter:
        name = "broken"

        async def complete(self, request: ModelRequest) -> ModelResponse:
            raise ConnectionError("socket closed")

    ex = Harness(BrokenAdapter()).run()
    assert ex.state is S.FAILED
    assert ex.error_code == "provider_error"
    assert "ConnectionError" in (ex.error_message or "")
    assert "socket closed" not in (ex.error_message or "")


def test_truncated_answer_is_not_reported_as_completed():
    truncated = ModelResponse(
        message=Message.assistant(text="The answer is 4"), stop_reason=StopReason.MAX_TOKENS
    )
    ex = Harness(ScriptedMockProvider([truncated])).run()
    assert ex.state is S.FAILED
    assert ex.error_code == "output_truncated"
    assert ex.result is None


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("reason", "error"),
    [("length", "output_truncated"), ("unexpected", InvalidModelResponse.code)],
)
def test_ollama_tool_call_must_wait_for_a_normal_stop(stream, reason, error):
    # On the wire a complete, valid call can arrive before the final stream line.
    reply = fake_ollama.tool_call_stream if stream else fake_ollama.tool_call_reply
    final_reply = fake_ollama.text_stream if stream else fake_ollama.text_reply
    with ScriptedHttpServer() as server:
        server.enqueue(
            reply({"name": "calculator", "arguments": CALC}, done_reason=reason),
            final_reply("never asked"),
        )
        h = Harness(OllamaProvider(base_url=server.url), stream=stream)
        ex = h.run()
        assert (ex.state, ex.error_code) == (S.FAILED, error)
        assert len(server.requests) == 1
    assert ex.result is None and ex.tool_calls == 0
    assert not any(e.type.value.startswith(("policy.", "tool.")) for e in h.sink.events)
    if reason == "length":
        assert (ex.usage.input_tokens, ex.usage.output_tokens) == (21, 7)


@pytest.mark.parametrize("stream", [False, True])
def test_end_turn_with_tool_calls_is_rejected_before_dispatch(stream):
    response = ModelResponse(
        message=Message.assistant(tool_calls=(calc_call(),)), stop_reason=StopReason.END_TURN
    )
    provider = ScriptedMockProvider([response, final("never asked")])
    h = Harness(provider, stream=stream)
    ex = h.run()
    assert (ex.state, ex.error_code) == (S.FAILED, InvalidModelResponse.code)
    assert ex.tool_calls == 0 and len(provider.requests) == 1
    assert not any(e.type.value.startswith(("policy.", "tool.")) for e in h.sink.events)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("arguments", [CALC, {}, {"operation": "multiply"}])
def test_no_tool_of_a_truncated_answer_runs_whichever_provider_sent_it(stream, arguments):
    """ADR-0024, decision 46. An answer cut at the output token limit can
    carry a tool call that parses and is still not what the model was
    writing. Nothing of it reaches the policy or a tool."""
    truncated = ModelResponse(
        message=Message.assistant(
            text="I will ", tool_calls=(ToolCall(id="c1", name="calculator", arguments=arguments),)
        ),
        stop_reason=StopReason.MAX_TOKENS,
    )
    provider = ScriptedMockProvider([truncated, final("never asked")])
    h = Harness(provider, stream=stream)
    ex = h.run()
    assert (ex.state, ex.error_code) == (S.FAILED, "output_truncated")
    assert "1 tool call(s)" in (ex.error_message or "") and "not run" in (ex.error_message or "")
    assert ex.result is None and ex.tool_calls == 0 and len(provider.requests) == 1
    kinds = [event.type.value for event in h.sink.events]
    assert not [kind for kind in kinds if kind.startswith(("tool.", "policy."))], kinds
    assert all(message.role is not Role.TOOL for message in ex.messages)
