import typing

import pytest

from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError
from vanthor.gateway.factory import (
    DEFAULT_MOCK_MODEL,
    PROVIDER_NAMES,
    ProviderConfig,
    build_provider,
)
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.gateway.ollama import OllamaProvider
from vanthor.gateway.provider import ModelProvider


def test_default_is_the_mock():
    config = ProviderConfig()
    provider = build_provider(config)
    assert isinstance(provider, ArithmeticMockProvider)
    assert config.resolved_model() == DEFAULT_MOCK_MODEL


def test_builds_ollama_with_its_settings():
    config = ProviderConfig(
        provider="ollama",
        model="llama3.2",
        ollama_base_url="http://127.0.0.1:9999",
        timeout_seconds=5,
    )
    provider = build_provider(config)
    assert isinstance(provider, OllamaProvider)
    assert isinstance(provider, ModelProvider)
    assert provider.name == "ollama"
    assert provider.base_url == "http://127.0.0.1:9999"
    assert config.resolved_model() == "llama3.2"


def test_unknown_provider_is_a_clear_configuration_error():
    with pytest.raises(ConfigurationError, match=r"unknown provider 'skynet'.*mock, ollama"):
        build_provider(ProviderConfig(provider="skynet"))


def test_a_real_provider_requires_an_explicit_model():
    with pytest.raises(ConfigurationError, match="VANTHOR_MODEL"):
        build_provider(ProviderConfig(provider="ollama"))


def test_adapter_configuration_errors_surface_from_the_factory():
    config = ProviderConfig(provider="ollama", model="m", ollama_base_url="file:///etc/passwd")
    with pytest.raises(ConfigurationError, match="http:// or https://"):
        build_provider(config)


def test_settings_and_factory_agree_on_provider_names():
    # Settings validates VANTHOR_PROVIDER with a Literal (so mypy can check it),
    # and the factory has its own table. They must list the same providers.
    literal = Settings.model_fields["provider"].annotation
    assert set(typing.get_args(literal)) == set(PROVIDER_NAMES)


def test_every_listed_provider_can_be_built():
    for name in PROVIDER_NAMES:
        assert isinstance(build_provider(ProviderConfig(provider=name, model="m")), ModelProvider)
