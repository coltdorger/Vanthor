"""Clean a copy of conversational data for storage or reuse."""

from collections.abc import Callable

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.core.messages import Message
from vanthor.memory.runlog import cleaned_data


def clean_message(message: Message, clean: Callable[[str], str]) -> Message:
    """Handle tool arguments, their keys and tool results as well as plain text."""
    if not message.tool_calls and not message.tool_results:
        if message.text is None:
            return message
        text = clean(message.text)
        return message if text == message.text else message.model_copy(update={"text": text})
    try:
        return Message.model_validate(cleaned_data(message.model_dump(mode="json"), clean))
    except ValidationError as exc:
        raise StorageError("a message could not be safely redacted") from exc
