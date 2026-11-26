from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

import pytest

from vanthor.context.builder import ContextBuilder
from vanthor.core.errors import EmbeddingError
from vanthor.gateway.provider import ModelProvider
from vanthor.memory import AuditLog, Retriever, SessionStore
from vanthor.observability.events import EventBus, MemorySink
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import Execution, ExecutionLimits
from vanthor.security.policy import AllowlistPolicy, Approver, PermissionPolicy
from vanthor.tools.builtin import builtin_registry
from vanthor.tools.registry import ToolRegistry


@pytest.fixture
def plugin_factory(tmp_path, monkeypatch):
    """Throwaway plugin packages in a directory that is on ``sys.path``."""
    import importlib

    from tests.plugin_helpers import PluginFactory

    root = tmp_path / "plugin_packages"
    root.mkdir()
    monkeypatch.syspath_prepend(str(root))
    factory = PluginFactory(root, monkeypatch)
    yield factory
    for module in factory.modules:
        sys.modules.pop(module, None)
    importlib.invalidate_caches()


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
        knowledge: Retriever | None = None,
        audit: AuditLog | None = None,
        audit_key: bytes | None = None,
        **runtime_options: Any,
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
            knowledge=knowledge,
            audit=audit,
            audit_key=audit_key,
            # prices=, spending=, stop_check=, secrets= (ADR-0018, slice 2).
            **runtime_options,
        )

    def run(self, objective: str = "Calculate 25 multiplied by 17", **kw: Any) -> Execution:
        return self.runtime.run_sync(objective, **kw)


class FakeEmbedder:
    """A deterministic embedder: one axis per topic word, no network.

    A text's vector counts how often each topic's words appear in it, so two
    texts about the same topic point the same way even when they share no
    word ("automobile" and "car"), which is what a real embedding model adds
    over lexical search.
    """

    TOPICS: tuple[tuple[str, ...], ...] = (
        ("car", "automobile", "vehicle", "engine"),
        ("cat", "feline", "kitten", "purr"),
        ("deploy", "release", "rollout", "ship"),
    )

    def __init__(self, model: str = "fake-embed-1", *, fail: str | None = None) -> None:
        self._model = model
        self.fail = fail
        self.calls: list[list[str]] = []

    @property
    def model(self) -> str:
        return self._model

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail is not None:
            raise EmbeddingError(self.fail)
        return [self.vector(text) for text in texts]

    def vector(self, text: str) -> list[float]:
        words = text.lower().replace(".", " ").replace("?", " ").split()
        counts = [float(sum(words.count(word) for word in topic)) for topic in self.TOPICS]
        # A constant last axis keeps a text with no topic word from being a
        # zero vector, which has no direction.
        return [*counts, 0.1]


@pytest.fixture
def harness() -> Callable[..., Harness]:
    return Harness
