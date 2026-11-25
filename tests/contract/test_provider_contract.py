"""The provider contract (ADR-0011): behavior every ModelProvider must have.

Each test runs once per driver in :data:`tests.contract.drivers.DRIVERS`. A
new adapter is done when it passes this file unchanged.
"""

import json

import pytest

from tests.conftest import Harness, run
from tests.contract.drivers import (
    EXPECTED_RETRYABLE,
    FINAL_ANSWER,
    TOOL_ARGUMENTS,
    TOOL_NAME,
    Failure,
    Malformation,
    ProviderDriver,
)
from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, Role, ToolCall, ToolResult
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse, StopReason
from vanthor.runtime.state import ExecutionState
from vanthor.tools.builtin.calculator import calculator_tool

MODEL = "contract-model"
TOOLS = (calculator_tool.spec(),)


def request_for(*messages: Message) -> ModelRequest:
    return ModelRequest(model=MODEL, system="You are a test.", messages=messages, tools=TOOLS)


def complete(driver: ProviderDriver, *messages: Message) -> ModelResponse:
    response = run(driver.provider.complete(request_for(*messages)))
    assert isinstance(response, ModelResponse)
    return response


def test_satisfies_the_protocol(driver: ProviderDriver):
    assert isinstance(driver.provider, ModelProvider)
    assert isinstance(driver.provider.name, str) and driver.provider.name


def test_text_answer_ends_the_turn(driver: ProviderDriver):
    prompt = driver.prime_text_answer()
    response = complete(driver, Message.user(prompt))

    assert response.stop_reason is StopReason.END_TURN
    assert response.message.role is Role.ASSISTANT
    assert response.message.text and response.message.text.strip()
    assert response.message.tool_calls == ()


def test_tool_request_is_a_well_formed_tool_call(driver: ProviderDriver):
    prompt = driver.prime_tool_call()
    response = complete(driver, Message.user(prompt))

    assert response.stop_reason is StopReason.TOOL_USE
    assert response.message.role is Role.ASSISTANT
    assert len(response.message.tool_calls) == 1
    call = response.message.tool_calls[0]
    assert isinstance(call, ToolCall)
    assert isinstance(call.id, str) and call.id
    assert call.name == TOOL_NAME
    # Arguments arrive as a JSON object with the model's values intact, never
    # as an encoded string the runtime would have to parse.
    assert isinstance(call.arguments, dict)
    assert call.arguments == TOOL_ARGUMENTS
    assert json.loads(json.dumps(call.arguments)) == TOOL_ARGUMENTS


def test_tool_call_ids_are_never_reused(driver: ProviderDriver):
    # The runtime runs each tool-call ID at most once per execution, so two
    # separate requests for the same tool must not share an ID.
    first = complete(driver, Message.user(driver.prime_tool_call()))
    second = complete(driver, Message.user(driver.prime_tool_call()))
    assert first.message.tool_calls[0].id != second.message.tool_calls[0].id


def test_tool_results_round_trip_into_the_next_request(driver: ProviderDriver):
    prompt = driver.prime_tool_call()
    first = complete(driver, Message.user(prompt))
    call = first.message.tool_calls[0]

    content = json.dumps({**TOOL_ARGUMENTS, "result": 425})
    result = ToolResult(tool_call_id=call.id, tool_name=call.name, content=content)
    driver.prime_answer_after_tool()
    second = complete(driver, Message.user(prompt), first.message, Message.tool((result,)))

    assert driver.tool_results_seen() == [content]
    assert second.stop_reason is StopReason.END_TURN
    assert second.message.text == FINAL_ANSWER
    assert second.message.tool_calls == ()


def test_usage_is_reported_and_non_negative(driver: ProviderDriver):
    response = complete(driver, Message.user(driver.prime_text_answer()))
    assert isinstance(response.usage.input_tokens, int) and response.usage.input_tokens >= 0
    assert isinstance(response.usage.output_tokens, int) and response.usage.output_tokens >= 0
    assert response.usage.total_tokens >= 0
    assert isinstance(response.model, str) and response.model


def test_failures_surface_as_provider_errors(driver: ProviderDriver, failure: Failure):
    driver.prime_failure(failure)
    # pytest.raises(ProviderError) fails on any other exception type, which is
    # the "adapters never leak raw provider exceptions" rule.
    with pytest.raises(ProviderError) as caught:
        run(driver.provider.complete(request_for(Message.user("hello"))))

    assert caught.value.code == "provider_error"
    assert caught.value.message and "\n" not in caught.value.message
    assert isinstance(caught.value.retryable, bool)
    assert isinstance(caught.value.unmetered, bool)


def test_real_failures_are_classified_with_the_right_retryability(
    driver: ProviderDriver, classified_failure: Failure
):
    """The adapter decides ``retryable`` from what actually happened (ADR-0011).

    This runs only for drivers that produce the failure for real (a status
    code, a hung socket, a refused connection). A driver that scripts a
    ``ProviderError`` picks the flag itself, so checking it here would be
    checking the test's own input.
    """
    driver.prime_failure(classified_failure)
    with pytest.raises(ProviderError) as caught:
        run(driver.provider.complete(request_for(Message.user("hello"))))

    assert caught.value.retryable is EXPECTED_RETRYABLE[classified_failure]
    # A request that got an error status, or never connected, did no work. One
    # whose answer never came may have (ADR-0012).
    assert caught.value.unmetered is (classified_failure is Failure.TIMEOUT)


def test_unusable_responses_are_invalid_model_responses(
    driver: ProviderDriver, malformation: Malformation
):
    driver.prime_malformed(malformation)
    with pytest.raises(InvalidModelResponse) as caught:
        run(driver.provider.complete(request_for(Message.user("hello"))))
    assert caught.value.message and "\n" not in caught.value.message


# ------------------------------------------------- the v0.2 release gate
def test_the_same_workflow_runs_through_the_unmodified_runtime(driver: ProviderDriver):
    """Model -> tool -> model, identical for every provider, with no runtime changes."""
    prompt = driver.prime_tool_call()
    driver.prime_answer_after_tool()
    harness = Harness(driver.provider)
    execution = harness.run(prompt)

    assert execution.state is ExecutionState.COMPLETED
    assert execution.result == FINAL_ANSWER
    assert (execution.iterations, execution.tool_calls) == (2, 1)
    assert [m.role for m in execution.messages] == [
        Role.USER,
        Role.ASSISTANT,
        Role.TOOL,
        Role.ASSISTANT,
    ]
    tool_result = execution.messages[2].tool_results[0]
    assert not tool_result.is_error
    assert json.loads(tool_result.content)["result"] == 425
    # The real tool result, not a canned one, is what the provider was sent back.
    assert driver.tool_results_seen() == [tool_result.content]


def test_the_runtime_retries_exactly_the_retryable_failures(
    driver: ProviderDriver, failure: Failure
):
    """Retry policy lives in the runtime (ADR-0004), driven only by ``retryable``.

    Each driver primes one failure. Whatever comes after it also fails, so the
    run ends FAILED either way, and the number of retry events shows whether
    the runtime believed the failure was worth a second attempt.
    """
    driver.prime_failure(failure)
    harness = Harness(driver.provider)
    execution = harness.run("hello")

    retries = [e for e in harness.sink.events if e.type.value == "model.retry"]
    assert execution.state is ExecutionState.FAILED
    assert execution.error_code == "provider_error"
    assert len(retries) == (1 if EXPECTED_RETRYABLE[failure] else 0)


def test_an_unusable_response_fails_the_run_closed(
    driver: ProviderDriver, malformation: Malformation
):
    driver.prime_malformed(malformation)
    harness = Harness(driver.provider)
    execution = harness.run("hello")

    assert execution.state is ExecutionState.FAILED
    # "The model answered with garbage" is not "the provider is down": it has
    # its own code, and it is never retried.
    assert execution.error_code == "invalid_model_response"
    assert not any(e.type.value == "model.retry" for e in harness.sink.events)
    assert execution.result is None
    assert not any(e.type.value == "tool.completed" for e in harness.sink.events)
