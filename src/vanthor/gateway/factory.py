"""Provider selection: turn configuration into a :class:`ModelProvider`.

This is the one place that knows which adapters exist. Interfaces (the CLI
today, the HTTP API later) call :func:`build_provider` and hand the result to
the runtime, which is why adding a provider never touches ``runtime/``.

The factory lives in ``gateway/`` and takes its own small config type instead
of ``config.Settings``, because ``config`` imports ``runtime`` and ``gateway``
must not (AGENTS.md §5).
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.errors import ConfigurationError
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.gateway.ollama import DEFAULT_BASE_URL, DEFAULT_TIMEOUT_SECONDS, OllamaProvider
from vanthor.gateway.provider import ModelProvider

DEFAULT_MOCK_MODEL = "mock-arithmetic-1"


class ProviderConfig(BaseModel):
    """Everything needed to construct a provider, and nothing else."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str = "mock"
    model: str | None = None
    ollama_base_url: str = DEFAULT_BASE_URL
    timeout_seconds: float = Field(default=DEFAULT_TIMEOUT_SECONDS, gt=0)

    def resolved_model(self) -> str:
        """The model name to request, or a clear error if one is required.

        The mock has an obvious default. A real provider does not: guessing a
        model name would fail later with a confusing "model not found", so the
        user is asked to choose.
        """
        if self.model:
            return self.model
        if self.provider == "mock":
            return DEFAULT_MOCK_MODEL
        raise ConfigurationError(
            f"provider '{self.provider}' needs a model: set VANTHOR_MODEL or pass --model "
            "(for example --model llama3.2)"
        )


def _build_mock(config: ProviderConfig) -> ModelProvider:
    return ArithmeticMockProvider(config.resolved_model())


def _build_ollama(config: ProviderConfig) -> ModelProvider:
    return OllamaProvider(base_url=config.ollama_base_url, timeout_seconds=config.timeout_seconds)


_BUILDERS: dict[str, Callable[[ProviderConfig], ModelProvider]] = {
    "mock": _build_mock,
    "ollama": _build_ollama,
}

PROVIDER_NAMES: tuple[str, ...] = tuple(sorted(_BUILDERS))


def build_provider(config: ProviderConfig) -> ModelProvider:
    """Construct the configured provider.

    Raises :class:`ConfigurationError` for an unknown provider name, a missing
    model, or provider settings the adapter rejects.
    """
    builder = _BUILDERS.get(config.provider)
    if builder is None:
        raise ConfigurationError(
            f"unknown provider '{config.provider}': expected one of {', '.join(PROVIDER_NAMES)}"
        )
    config.resolved_model()  # fail on a missing model before constructing anything
    return builder(config)
