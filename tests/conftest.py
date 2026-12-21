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
from vanthor.observability.events import Event, EventBus, EventType, MemorySink
from vanthor.runtime.agent import AgentRuntime
from vanthor.runtime.execution import Execution, ExecutionLimits
from vanthor.security.policy import AllowlistPolicy, Approver, PermissionPolicy
from vanthor.tools.builtin import builtin_registry
from vanthor.tools.registry import ToolRegistry


@pytest.fixture
def inject_event_objective(monkeypatch):
    """Exercise sink redaction independently of the pre-dispatch prompt rejection."""
    publish = EventBus.publish

    def inject(text: str) -> None:
        def with_objective(bus: EventBus, event: Event) -> None:
            if event.type is EventType.EXECUTION_CREATED:
                event = event.model_copy(update={"data": {**event.data, "objective": text}})
            publish(bus, event)

        monkeypatch.setattr(EventBus, "publish", with_objective)

    return inject


@pytest.fixture(autouse=True)
def no_real_key_or_setting_reaches_a_test(monkeypatch):
    """No test sees a real provider key from the machine it runs on.

    A test that collects the keys of the environment (``stored_text_secrets``
    and friends) would otherwise find a real one, and an assertion that
    fails prints what it compared: the first real run, on a machine with
    ``VANTHOR_OPENROUTER_API_KEY`` set, printed the key in a test failure.
    Tests that need a key set a fake one themselves. Every other VANTHOR_
    setting of the machine goes too (a workspace or a price table set for a
    trial changed what the CLI tests saw): a test sets what it needs.
    """
    import os
    import re

    secret = re.compile(r"^VANTHOR_|^ANTHROPIC_API_KEY$|^AWS_BEARER_TOKEN_BEDROCK$")
    for name in list(os.environ):
        if secret.match(name):
            monkeypatch.delenv(name)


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


@pytest.fixture(autouse=True)
def no_plugin_host_outlives_its_test(monkeypatch):
    """Every plugin host process a test starts is gone when the test is over.

    ADR-0019: a host is ended and reaped when its command ends. This records
    every child the host module starts during a test, closes whatever the
    test itself left open (a test that builds a registry by hand has no
    command to end), and then requires that each child has been reaped: not
    running, and not a zombie.
    """
    from vanthor.plugins import host_process

    started: list[Any] = []
    real = host_process.subprocess.Popen

    class Recorded(real):  # type: ignore[type-arg,misc,valid-type]
        def __init__(self, *args: Any, **options: Any) -> None:
            super().__init__(*args, **options)
            command = self.args
            if isinstance(command, list) and str(command[-1]).endswith("host_child.py"):
                started.append(self)

    monkeypatch.setattr(host_process.subprocess, "Popen", Recorded)
    yield started
    host_process.close_all()
    assert host_process.live_hosts() == ()
    left = [process.pid for process in started if process.returncode is None]
    assert left == [], f"plugin host processes were left running or unreaped: {left}"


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
