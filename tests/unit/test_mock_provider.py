import pytest

from tests.conftest import run
from vanthor.core.errors import ProviderError
from vanthor.core.messages import Message, ToolResult
from vanthor.gateway.mock import ArithmeticMockProvider, ScriptedMockProvider, final
from vanthor.gateway.provider import ModelProvider, ModelRequest, StopReason
from vanthor.tools.builtin.calculator import calculator_tool

SPECS = (calculator_tool.spec(),)


def ask(text: str, tools=SPECS):
    return run(
        ArithmeticMockProvider().complete(
            ModelRequest(model="m", messages=(Message.user(text),), tools=tools)
        )
    )


def test_providers_satisfy_protocol():
    assert isinstance(ArithmeticMockProvider(), ModelProvider)
    assert isinstance(ScriptedMockProvider([final("x")]), ModelProvider)


@pytest.mark.parametrize(
    ("text", "operation", "a", "b"),
    [
        ("Calculate 25 multiplied by 17", "multiply", 25, 17),
        ("what is 3 plus 4?", "add", 3, 4),
        ("10 divided by 4", "divide", 10, 4),
        ("2 to the power of 8", "power", 2, 8),
        ("1.5 - 0.5", "subtract", 1.5, 0.5),
    ],
)
def test_arithmetic_mock_requests_calculator(text, operation, a, b):
    response = ask(text)
    assert response.stop_reason is StopReason.TOOL_USE
    call = response.message.tool_calls[0]
    assert call.name == "calculator"
    assert call.arguments == {"operation": operation, "a": a, "b": b}


def test_is_deterministic():
    assert ask("Calculate 25 multiplied by 17") == ask("Calculate 25 multiplied by 17")


def test_non_arithmetic_gets_a_direct_answer():
    response = ask("write me a poem")
    assert response.stop_reason is StopReason.END_TURN
    assert response.message.text


def test_does_not_call_unavailable_tools():
    assert ask("Calculate 2 plus 2", tools=()).stop_reason is StopReason.END_TURN


def test_phrases_tool_errors():
    request = ModelRequest(
        model="m",
        messages=(
            Message.user("x"),
            Message.tool(
                (ToolResult(tool_call_id="1", tool_name="calculator", content="no", is_error=True),)
            ),
        ),
    )
    response = run(ArithmeticMockProvider().complete(request))
    assert "could not complete" in (response.message.text or "")


def test_scripted_provider_exhaustion():
    provider = ScriptedMockProvider([final("one")])
    request = ModelRequest(model="m", messages=(Message.user("x"),))
    run(provider.complete(request))
    with pytest.raises(ProviderError, match="exhausted"):
        run(provider.complete(request))


def test_scripted_provider_repeat_last():
    provider = ScriptedMockProvider([final("again")], repeat_last=True)
    request = ModelRequest(model="m", messages=(Message.user("x"),))
    for _ in range(3):
        assert run(provider.complete(request)).message.text == "again"


def test_scripted_provider_requires_steps():
    with pytest.raises(ValueError, match="at least one"):
        ScriptedMockProvider([])
