import pytest
from pydantic import ValidationError

from vanthor.core.messages import Message, Role, ToolCall, ToolResult, Usage


def test_user_message_requires_text():
    with pytest.raises(ValidationError):
        Message(role=Role.USER)


def test_only_assistant_may_call_tools():
    call = ToolCall(id="1", name="calculator")
    with pytest.raises(ValidationError, match="only assistant"):
        Message(role=Role.USER, text="hi", tool_calls=(call,))


def test_tool_message_needs_results():
    with pytest.raises(ValidationError, match="at least one"):
        Message(role=Role.TOOL)


def test_tool_results_only_on_tool_messages():
    result = ToolResult(tool_call_id="1", tool_name="x", content="{}")
    with pytest.raises(ValidationError, match="only tool"):
        Message(role=Role.ASSISTANT, text="x", tool_results=(result,))


def test_messages_are_immutable():
    message = Message.user("hello")
    with pytest.raises(ValidationError):
        message.text = "changed"  # type: ignore[misc]


def test_extra_fields_forbidden():
    with pytest.raises(ValidationError):
        ToolCall(id="1", name="x", surprise=True)  # type: ignore[call-arg]


def test_usage_addition():
    total = Usage(input_tokens=3, output_tokens=4) + Usage(input_tokens=1, output_tokens=2)
    assert (total.input_tokens, total.output_tokens, total.total_tokens) == (4, 6, 10)
