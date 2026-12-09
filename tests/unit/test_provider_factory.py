import sys
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError
from vanthor.gateway.anthropic import AnthropicProvider
from vanthor.gateway.factory import (
    DEFAULT_MOCK_MODEL,
    PROVIDER_NAMES,
    ROUTER_MODEL_LABEL,
    ProviderConfig,
    RouteConfig,
    build_provider,
    is_provider_name,
    load_routes,
)
from vanthor.gateway.mock import ArithmeticMockProvider
from vanthor.gateway.ollama import OllamaProvider
from vanthor.gateway.provider import ModelProvider
from vanthor.gateway.routing import RoutingProvider
from vanthor.gateway.streaming import StreamingModelProvider

FAKE_KEY = "sk-ant-test-FAKE-KEY-do-not-use-0123456789"  # not a real key
EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples"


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
    with pytest.raises(
        ConfigurationError,
        match=r"unknown provider 'skynet'.*anthropic, bedrock, mock, ollama, router",
    ):
        build_provider(ProviderConfig(provider="skynet"))


def test_a_real_provider_requires_an_explicit_model():
    with pytest.raises(ConfigurationError, match="VANTHOR_MODEL"):
        build_provider(ProviderConfig(provider="ollama"))


def test_adapter_configuration_errors_surface_from_the_factory():
    config = ProviderConfig(provider="ollama", model="m", ollama_base_url="file:///etc/passwd")
    with pytest.raises(ConfigurationError, match="http:// or https://"):
        build_provider(config)


def test_settings_and_factory_agree_on_provider_names():
    # Until ADR-0024 slice 3 Settings held a Literal of the names. A chain's
    # name (route_NAME) can't be in a Literal, so Settings asks the factory
    # now. They must still agree: every name the factory builds is accepted,
    # and a name it has no builder for is refused when settings are loaded.
    for name in PROVIDER_NAMES:
        assert Settings(provider=name).provider == name and is_provider_name(name)
    for name in ("openai", "Mock", "", "route_", "route_Chat", "router_chat", "route_a b"):
        assert not is_provider_name(name), name
        with pytest.raises(ValidationError):
            Settings(provider=name)


def test_every_listed_provider_can_be_built():
    # The router is the one provider made of others, so it also needs a route.
    routes = (RouteConfig(provider="mock"),)
    for name in PROVIDER_NAMES:
        config = ProviderConfig(
            provider=name,
            model="m",
            routes=routes,
            anthropic_api_key=SecretStr(FAKE_KEY),
            bedrock_api_key=SecretStr(FAKE_KEY),
        )
        assert isinstance(build_provider(config), ModelProvider)


# --------------------------------------------------------------- anthropic
def test_builds_anthropic_with_its_settings():
    config = ProviderConfig(
        provider="anthropic",
        model="test-model",
        anthropic_api_key=SecretStr(FAKE_KEY),
        anthropic_base_url="http://127.0.0.1:9999",
        timeout_seconds=5,
    )
    provider = build_provider(config)
    assert isinstance(provider, AnthropicProvider)
    assert isinstance(provider, StreamingModelProvider)
    assert (provider.name, provider.base_url) == ("anthropic", "http://127.0.0.1:9999")
    assert config.resolved_model() == "test-model"


def test_anthropic_has_no_default_model():
    # A guessed model name would fail later as "model not found", and a
    # hardcoded one would go stale. The user chooses, as for Ollama.
    config = ProviderConfig(provider="anthropic", anthropic_api_key=SecretStr(FAKE_KEY))
    with pytest.raises(ConfigurationError, match="VANTHOR_MODEL"):
        build_provider(config)


def test_anthropic_without_a_key_names_the_variable_to_set():
    with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY"):
        build_provider(ProviderConfig(provider="anthropic", model="test-model"))


def test_anthropic_without_the_sdk_says_how_to_install_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)  # what a base install looks like
    config = ProviderConfig(
        provider="anthropic", model="test-model", anthropic_api_key=SecretStr(FAKE_KEY)
    )
    with pytest.raises(ConfigurationError, match=r"uv sync --extra anthropic"):
        build_provider(config)
    # The other providers do not care.
    assert isinstance(build_provider(ProviderConfig()), ArithmeticMockProvider)


def test_a_route_can_name_the_anthropic_provider():
    config = ProviderConfig(
        provider="router",
        anthropic_api_key=SecretStr(FAKE_KEY),
        routes=(
            RouteConfig(provider="ollama", model="llama3.2", name="local"),
            RouteConfig(provider="anthropic", model="test-model", name="hosted"),
        ),
    )
    router = build_provider(config)
    assert isinstance(router, RoutingProvider)
    hosted = router.routes[1]
    assert (hosted.name, hosted.model) == ("hosted", "test-model")
    assert isinstance(hosted.provider, AnthropicProvider)


def test_an_anthropic_route_needs_a_key_and_a_model():
    route = RouteConfig(provider="anthropic", model="test-model")
    with pytest.raises(ConfigurationError, match="ANTHROPIC_API_KEY"):
        build_provider(ProviderConfig(provider="router", routes=(route,)))
    with pytest.raises(ConfigurationError, match="needs a model"):
        build_provider(
            ProviderConfig(
                provider="router",
                anthropic_api_key=SecretStr(FAKE_KEY),
                routes=(RouteConfig(provider="anthropic"),),
            )
        )


# ------------------------------------------------------------------ router
def test_builds_a_router_from_route_configs():
    config = ProviderConfig(
        provider="router",
        ollama_base_url="http://127.0.0.1:9999",
        routes=(
            RouteConfig(provider="ollama", model="llama3.2", name="local", supports_tools=False),
            RouteConfig(provider="mock"),
        ),
    )
    router = build_provider(config)
    assert isinstance(router, RoutingProvider) and router.name == "router"
    assert config.resolved_model() == ROUTER_MODEL_LABEL
    local, mock = router.routes
    assert (local.name, local.model, local.supports_tools) == ("local", "llama3.2", False)
    assert isinstance(local.provider, OllamaProvider)
    assert local.provider.base_url == "http://127.0.0.1:9999"
    # Name and model default the same way they do for a standalone provider.
    assert (mock.name, mock.model, mock.supports_tools) == ("mock", DEFAULT_MOCK_MODEL, True)


@pytest.mark.parametrize(
    ("routes", "message"),
    [
        ((), "needs routes"),
        ((RouteConfig(provider="skynet"),), "route provider 'skynet'"),
        ((RouteConfig(provider="router"),), "route provider 'router'"),  # no nesting via config
        ((RouteConfig(provider="ollama"),), "needs a model"),
        ((RouteConfig(provider="mock"), RouteConfig(provider="mock")), "used more than once"),
        ((RouteConfig(provider="mock", name="has space"),), "invalid route name"),
    ],
)
def test_router_configuration_errors_are_clear(routes, message):
    with pytest.raises(ConfigurationError, match=message):
        build_provider(ProviderConfig(provider="router", routes=routes))


def test_load_routes_reads_the_documented_example():
    routes = load_routes(EXAMPLES / "routes.json")
    assert [(r.name, r.provider, r.model, r.supports_tools) for r in routes] == [
        ("local", "ollama", "llama3.2", True),
        ("offline-demo", "mock", None, True),
    ]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("not json", "not valid JSON"),
        ("[]", "must contain a JSON object"),
        ('{"routes": []}', "invalid routes file.*routes"),
        ('{"routes": [{"provider": "mock", "modle": "x"}]}', r"routes\.0\.modle"),
        ('{"routes": [{"provider": "mock"}], "extra": 1}', "extra"),
    ],
)
def test_bad_routes_files_are_configuration_errors(tmp_path, content, message):
    path = tmp_path / "routes.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigurationError, match=message):
        load_routes(path)


def test_a_missing_routes_file_is_a_configuration_error(tmp_path):
    with pytest.raises(ConfigurationError, match="cannot read routes file"):
        load_routes(tmp_path / "absent.json")
