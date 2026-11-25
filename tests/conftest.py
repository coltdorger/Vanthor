from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from vanthor.context.builder import ContextBuilder
from vanthor.gateway.provider import ModelProvider
from vanthor.memory import SessionStore
from vanthor.observability.events import EventBus, MemorySink
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import Execution, ExecutionLimits
from vanthor.security.policy import AllowlistPolicy, Approver, PermissionPolicy
from vanthor.tools.builtin import builtin_registry
from vanthor.tools.registry import ToolRegistry


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


class Harness:
    """A runtime wired to a memory sink, for asserting on events."""

    def __init__(
        self,
        provider: ModelProvider,
        *,
        registry: ToolRegistry | None = None,
        policy: PermissionPolicy | None = None,
        limits: ExecutionLimits | None = None,
        approver: Approver | None = None,
        stream: bool = False,
        sessions: SessionStore | None = None,
        context: ContextBuilder | None = None,
    ) -> None:
        self.sink = MemorySink()
        self.runtime = AgentRuntime(
            provider=provider,
            registry=registry or builtin_registry(),
            policy=policy if policy is not None else AllowlistPolicy(["calculator"]),
            limits=limits,
            approver=approver,
            events=EventBus([self.sink]),
            stream=stream,
            sessions=sessions,
            context=context,
        )

    def run(self, objective: str = "Calculate 25 multiplied by 17", **kw: Any) -> Execution:
        return self.runtime.run_sync(objective, **kw)


@pytest.fixture
def harness() -> Callable[..., Harness]:
    return Harness
