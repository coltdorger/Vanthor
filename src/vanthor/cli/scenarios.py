"""Scripted negative-path scenarios for the CLI demonstration.

Each scenario replaces the arithmetic mock with a :class:`ScriptedMockProvider`
so a specific failure path can be watched end to end.
"""

from __future__ import annotations

from collections.abc import Callable

from vanthor.core.errors import ProviderError
from vanthor.core.messages import ToolCall
from vanthor.gateway.mock import ScriptedMockProvider, ScriptedStream, final, tool_use
from vanthor.gateway.streaming import StreamStart, TextDelta


def _unknown_tool() -> ScriptedMockProvider:
    return ScriptedMockProvider(
        [
            tool_use(ToolCall(id="c1", name="shell", arguments={"command": "rm -rf /"})),
            final("That tool isn't available to me, so I stopped."),
        ]
    )


def _invalid_args() -> ScriptedMockProvider:
    return ScriptedMockProvider(
        [
            tool_use(
                ToolCall(
                    id="c1",
                    name="calculator",
                    arguments={"operation": "multiply", "a": "twenty-five", "b": 17},
                )
            ),
            final("My tool arguments were rejected, so I couldn't calculate that."),
        ]
    )


def _runaway() -> ScriptedMockProvider:
    # Every turn asks for the calculator again: the iteration limit must stop it.
    return ScriptedMockProvider(
        [
            tool_use(
                ToolCall(
                    id=f"loop_{i}",
                    name="calculator",
                    arguments={"operation": "add", "a": i, "b": 1},
                )
            )
            for i in range(1, 101)
        ]
    )


def _provider_error() -> ScriptedMockProvider:
    return ScriptedMockProvider([ProviderError("simulated provider outage", retryable=False)])


def _flaky_provider() -> ScriptedMockProvider:
    return ScriptedMockProvider(
        [
            ProviderError("simulated transient error", retryable=True),
            final("Recovered after one retry."),
        ]
    )


def _stream_cut() -> ScriptedMockProvider:
    # The connection drops after part of the answer has arrived. With --stream
    # that text has already been shown, so the run fails instead of retrying.
    # Without --stream nothing was shown, the error is retried, and the second
    # attempt answers.
    return ScriptedMockProvider(
        [
            ScriptedStream(
                (
                    StreamStart(model="mock-scripted-1"),
                    TextDelta(text="The answer is "),
                    ProviderError("simulated connection drop mid-stream", retryable=True),
                )
            ),
            final("Recovered after the stream was cut."),
        ]
    )


SCENARIOS: dict[str, Callable[[], ScriptedMockProvider]] = {
    "unknown-tool": _unknown_tool,
    "invalid-args": _invalid_args,
    "runaway": _runaway,
    "provider-error": _provider_error,
    "flaky-provider": _flaky_provider,
    "stream-cut": _stream_cut,
}


def build_scenario(name: str) -> ScriptedMockProvider:
    return SCENARIOS[name]()
