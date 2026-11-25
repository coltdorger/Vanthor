import pytest

from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError


def test_defaults():
    settings = Settings.from_env({})
    assert settings.provider == "mock"
    assert settings.allowed_tools == ("calculator",)
    assert settings.limits().max_iterations == 8
    assert settings.model is None  # the provider's default
    assert settings.ollama_base_url == "http://127.0.0.1:11434"
    assert settings.provider_timeout_seconds == 60.0
    assert settings.provider_config().resolved_model() == "mock-arithmetic-1"


def test_provider_settings_reach_the_provider_config():
    settings = Settings.from_env(
        {
            "VANTHOR_PROVIDER": "ollama",
            "VANTHOR_MODEL": "llama3.2",
            "VANTHOR_OLLAMA_BASE_URL": "http://127.0.0.1:8080/",
            "VANTHOR_PROVIDER_TIMEOUT_SECONDS": "12.5",
        }
    )
    config = settings.provider_config()
    assert (config.provider, config.resolved_model()) == ("ollama", "llama3.2")
    assert config.ollama_base_url == "http://127.0.0.1:8080"
    assert config.timeout_seconds == 12.5


def test_reads_prefixed_environment():
    settings = Settings.from_env(
        {
            "VANTHOR_MAX_ITERATIONS": "3",
            "VANTHOR_ALLOWED_TOOLS": " calculator , other ",
            "VANTHOR_TIMEOUT_SECONDS": "1.5",
            "UNRELATED": "ignored",
        }
    )
    assert settings.max_iterations == 3
    assert settings.allowed_tools == ("calculator", "other")
    assert settings.timeout_seconds == 1.5


def test_empty_allowlist_means_deny_all():
    assert Settings.from_env({"VANTHOR_ALLOWED_TOOLS": ","}).allowed_tools == ()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("VANTHOR_MAX_ITERATIONS", "0"),
        ("VANTHOR_MAX_ITERATIONS", "many"),
        ("VANTHOR_PROVIDER", "openai"),
        ("VANTHOR_LOG_LEVEL", "LOUD"),
        ("VANTHOR_TIMEOUT_SECONDS", "-1"),
        ("VANTHOR_OLLAMA_BASE_URL", "file:///etc/passwd"),
        ("VANTHOR_OLLAMA_BASE_URL", "localhost:11434"),
        ("VANTHOR_PROVIDER_TIMEOUT_SECONDS", "0"),
    ],
)
def test_invalid_values_fail_fast(key, value):
    with pytest.raises(ConfigurationError, match=key):
        Settings.from_env({key: value})
