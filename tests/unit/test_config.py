from decimal import Decimal
from pathlib import Path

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
        ("VANTHOR_ANTHROPIC_BASE_URL", "http://api.example.com"),
        ("VANTHOR_ANTHROPIC_BASE_URL", "ftp://127.0.0.1"),
        ("VANTHOR_PROVIDER_TIMEOUT_SECONDS", "0"),
        ("VANTHOR_MAX_PROVIDER_RETRIES", "6"),
        ("VANTHOR_MAX_PROVIDER_RETRIES", "-1"),
    ],
)
def test_invalid_values_fail_fast(key, value):
    with pytest.raises(ConfigurationError, match=key):
        Settings.from_env({key: value})


# ------------------------------------------------------------------ anthropic
FAKE_KEY = "sk-ant-test-FAKE-KEY-do-not-use-0123456789"  # not a real key


def test_anthropic_settings_reach_the_provider_config():
    settings = Settings.from_env(
        {
            "VANTHOR_PROVIDER": "anthropic",
            "VANTHOR_MODEL": "test-model",
            "ANTHROPIC_API_KEY": FAKE_KEY,
            "VANTHOR_ANTHROPIC_BASE_URL": "http://127.0.0.1:9999/",
            "VANTHOR_PROVIDER_TIMEOUT_SECONDS": "12.5",
        }
    )
    config = settings.provider_config()
    assert (config.provider, config.resolved_model()) == ("anthropic", "test-model")
    assert config.anthropic_base_url == "http://127.0.0.1:9999"
    assert config.timeout_seconds == 12.5
    assert config.anthropic_api_key is not None
    assert config.anthropic_api_key.get_secret_value() == FAKE_KEY


def test_the_api_key_has_one_name_and_no_default():
    assert Settings.from_env({}).anthropic_api_key is None
    assert Settings.from_env({"ANTHROPIC_API_KEY": ""}).anthropic_api_key is None
    # The prefixed spelling is not an alias: one variable to set and to rotate.
    assert Settings.from_env({"VANTHOR_ANTHROPIC_API_KEY": FAKE_KEY}).anthropic_api_key is None


def test_the_api_key_never_shows_when_settings_are_printed_or_serialized():
    settings = Settings.from_env({"VANTHOR_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": FAKE_KEY})
    config = settings.provider_config()
    for shown in (
        repr(settings),
        str(settings),
        settings.model_dump_json(),
        repr(settings.model_dump()),
        repr(config),
        config.model_dump_json(),
    ):
        assert FAKE_KEY not in shown
    assert "**********" in repr(settings)


def test_a_configuration_error_next_to_the_key_does_not_repeat_it():
    with pytest.raises(ConfigurationError) as caught:
        Settings.from_env({"ANTHROPIC_API_KEY": FAKE_KEY, "VANTHOR_MAX_ITERATIONS": "0"})
    assert FAKE_KEY not in caught.value.message and FAKE_KEY not in repr(caught.value)


# ------------------------------------------------------------------ usage, cost, routing
EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples"
PRICES = str(EXAMPLES / "price-table.json")
ROUTES = str(EXAMPLES / "routes.json")


def test_cost_and_routing_defaults_are_off():
    settings = Settings.from_env({})
    assert settings.price_table is None and settings.routes_file is None
    assert settings.max_cost is None and settings.limits().max_cost is None
    assert settings.limits().max_provider_retries == 1
    assert settings.prices().prices == ()  # nothing known, so costs are unknown
    assert settings.provider_config().routes == ()


def test_price_table_and_max_cost_reach_the_runtime_types():
    settings = Settings.from_env({"VANTHOR_PRICE_TABLE": PRICES, "VANTHOR_MAX_COST": "0.25"})
    assert settings.limits().max_cost == Decimal("0.25")  # parsed from text, never a float
    assert settings.prices().price_for("mock", "mock-arithmetic-1") is not None


def test_max_cost_without_a_price_table_fails_at_startup():
    with pytest.raises(ConfigurationError, match="VANTHOR_MAX_COST needs VANTHOR_PRICE_TABLE"):
        Settings.from_env({"VANTHOR_MAX_COST": "1"})


@pytest.mark.parametrize("value", ["-0.01", "NaN", "Infinity", "lots"])
def test_invalid_max_cost_fails_fast(value):
    with pytest.raises(ConfigurationError, match="VANTHOR_MAX_COST"):
        Settings.from_env({"VANTHOR_PRICE_TABLE": PRICES, "VANTHOR_MAX_COST": value})


def test_a_bad_price_table_path_is_reported_when_it_is_loaded(tmp_path):
    settings = Settings.from_env({"VANTHOR_PRICE_TABLE": str(tmp_path / "absent.json")})
    with pytest.raises(ConfigurationError, match="cannot read price table"):
        settings.prices()


def test_router_settings_load_the_routes_file():
    settings = Settings.from_env(
        {
            "VANTHOR_PROVIDER": "router",
            "VANTHOR_ROUTES_FILE": ROUTES,
            "VANTHOR_MAX_PROVIDER_RETRIES": "2",
        }
    )
    config = settings.provider_config()
    assert [r.provider for r in config.routes] == ["ollama", "mock"]
    assert config.resolved_model() == "auto"
    assert settings.limits().max_provider_retries == 2


def test_the_routes_file_is_ignored_unless_the_router_is_selected(tmp_path):
    # Leaving VANTHOR_ROUTES_FILE set while switching back to one provider is fine.
    settings = Settings.from_env({"VANTHOR_ROUTES_FILE": str(tmp_path / "absent.json")})
    assert settings.provider_config().routes == ()


def test_plugin_modules_and_audit_come_from_the_environment():
    settings = Settings.from_env({})
    assert settings.plugin_modules == () and settings.audit is False
    settings = Settings.from_env(
        {"VANTHOR_PLUGIN_MODULES": "one_plugin, another_plugin ,", "VANTHOR_AUDIT": "true"}
    )
    assert settings.plugin_modules == ("one_plugin", "another_plugin") and settings.audit is True


def test_a_plugin_module_must_be_a_top_level_package_name():
    for bad in ("os.path", "../evil", "a b", "9lives", "x" * 65):
        with pytest.raises(ConfigurationError, match="VANTHOR_PLUGIN_MODULES"):
            Settings.from_env({"VANTHOR_PLUGIN_MODULES": bad})


def test_usage_recording_and_the_stop_file_are_off_and_beside_the_database_by_default(tmp_path):
    settings = Settings.from_env({"VANTHOR_DB_PATH": str(tmp_path / "d" / "vanthor.db")})
    assert settings.record_usage is False and settings.stop_file is None
    assert settings.stop_file_path() == tmp_path / "d" / "STOP"

    chosen = Settings.from_env(
        {"VANTHOR_RECORD_USAGE": "true", "VANTHOR_STOP_FILE": str(tmp_path / "halt")}
    )
    assert chosen.record_usage is True and chosen.stop_file_path() == tmp_path / "halt"
    with pytest.raises(ConfigurationError):
        Settings.from_env({"VANTHOR_RECORD_USAGE": "sometimes"})


def test_plugins_run_in_a_host_process_unless_the_operator_says_otherwise():
    # ADR-0019: the default is the isolated one, and the other must be asked for by name.
    assert Settings.from_env({}).plugin_isolation == "process"
    chosen = Settings.from_env({"VANTHOR_PLUGIN_ISOLATION": "in_process"})
    assert chosen.plugin_isolation == "in_process"
    for value in ("none", "off", "In_Process", "thread"):
        with pytest.raises(ConfigurationError, match="VANTHOR_PLUGIN_ISOLATION"):
            Settings.from_env({"VANTHOR_PLUGIN_ISOLATION": value})
