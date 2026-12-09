"""Bedrock adapter details the provider contract suite does not cover (ADR-0023)."""

import pytest
from pydantic import SecretStr

from tests.conftest import run
from tests.contract import fake_bedrock
from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply
from vanthor.cli import locality
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError, InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, ToolCall, ToolResult
from vanthor.gateway.bedrock import BedrockProvider, default_base_url
from vanthor.gateway.factory import (
    ProviderConfig,
    RouteConfig,
    build_provider,
    is_provider_name,
    provider_name,
)
from vanthor.gateway.provider import ModelRequest, StopReason, ToolSpec
from vanthor.gateway.routing import RoutingProvider
from vanthor.memory.sqlite_marks import write_local_only
from vanthor.security.secrets import reserved_variable

KEY = SecretStr(fake_bedrock.FAKE_API_KEY)
MODEL = "us.amazon.ergo-1.0"
TOOL = ToolSpec(name="calculator", description="Adds.", input_schema={"type": "object"})


def provider_for(server: ScriptedHttpServer) -> BedrockProvider:
    return BedrockProvider(api_key=KEY, base_url=server.url, timeout_seconds=5)


def complete(provider: BedrockProvider, *messages: Message, **extra: object):
    request = ModelRequest(model=MODEL, messages=messages, **extra)  # type: ignore[arg-type]
    return run(provider.complete(request))


def test_request_carries_the_key_the_model_path_and_converse_shapes():
    with ScriptedHttpServer() as server:
        server.enqueue(fake_bedrock.text_reply("4"))
        history = (
            Message.system("Extra rule."),
            Message.user("What is 2+2?"),
            Message.assistant(
                tool_calls=(ToolCall(id="t1", name="calculator", arguments={"a": 2}),)
            ),
            Message.tool((ToolResult(tool_call_id="t1", tool_name="calculator", content="4"),)),
            Message.user("Thanks."),
        )
        response = complete(
            provider_for(server),
            *history,
            system="Be brief.",
            tools=(TOOL,),
            max_output_tokens=8192,
        )
        sent = server.last_request
    assert response.message.text == "4"
    assert sent.path == "/model/us.amazon.ergo-1.0/converse"
    assert sent.headers["authorization"] == f"Bearer {fake_bedrock.FAKE_API_KEY}"
    body = sent.json()
    assert body["system"] == [{"text": "Be brief."}, {"text": "Extra rule."}]
    assert body["inferenceConfig"] == {"maxTokens": 8192}
    assert body["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"] == {"json": {"type": "object"}}
    # Turns alternate: the tool result and the next user text share one user turn.
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert body["messages"][1]["content"] == [
        {"toolUse": {"toolUseId": "t1", "name": "calculator", "input": {"a": 2}}}
    ]
    assert body["messages"][2]["content"] == [
        {"toolResult": {"toolUseId": "t1", "content": [{"text": "4"}], "status": "success"}},
        {"text": "Thanks."},
    ]


def test_reasoning_blocks_are_dropped_and_usage_is_read():
    body = fake_bedrock.converse_body(
        [{"reasoningContent": {"reasoningText": {"text": "thinking..."}}}, {"text": "Done."}]
    )
    with ScriptedHttpServer() as server:
        server.enqueue(json_reply(body))
        response = complete(provider_for(server), Message.user("Go."))
    assert response.message.text == "Done."
    assert response.stop_reason is StopReason.END_TURN
    assert (response.usage.input_tokens, response.usage.output_tokens) == (21, 7)
    assert response.model == MODEL


def test_unknown_blocks_and_stop_reasons_are_rejected():
    with ScriptedHttpServer() as server:
        server.enqueue(json_reply(fake_bedrock.converse_body([{"image": {}}])))
        server.enqueue(json_reply(fake_bedrock.converse_body([{"text": "x"}], "surprise")))
        server.enqueue(json_reply(fake_bedrock.converse_body([{"text": "x"}], "tool_use")))
        provider = provider_for(server)
        for _ in range(3):
            with pytest.raises(InvalidModelResponse):
                complete(provider, Message.user("Go."))


def test_truncation_and_filtering():
    with ScriptedHttpServer() as server:
        server.enqueue(fake_bedrock.text_reply("cut", "max_tokens"))
        server.enqueue(fake_bedrock.text_reply("no", "guardrail_intervened"))
        provider = provider_for(server)
        assert complete(provider, Message.user("Go.")).stop_reason is StopReason.MAX_TOKENS
        with pytest.raises(ProviderError) as blocked:
            complete(provider, Message.user("Go."))
    assert blocked.value.retryable is False


def test_repeated_tool_ids_are_replaced():
    block = fake_bedrock.tool_use_block("calculator", {"a": 1}, "same")
    with ScriptedHttpServer() as server:
        server.enqueue(fake_bedrock.tool_call_reply(block, block))
        response = complete(provider_for(server), Message.user("Go."))
    ids = [call.id for call in response.message.tool_calls]
    assert ids[0] == "same" and ids[1] != "same"


def test_errors_never_quote_the_key():
    echo = f'{{"message": "bad token {fake_bedrock.FAKE_API_KEY}"}}'.encode()
    with ScriptedHttpServer() as server:
        server.enqueue(Reply(status=403, body=echo))
        with pytest.raises(ProviderError) as failure:
            complete(provider_for(server), Message.user("Go."))
    assert fake_bedrock.FAKE_API_KEY not in str(failure.value)
    assert "[redacted]" in str(failure.value)
    assert "AWS_BEARER_TOKEN_BEDROCK" in str(failure.value)
    assert failure.value.retryable is False


def test_endpoint_rules():
    assert default_base_url("us-west-2") == "https://bedrock-runtime.us-west-2.amazonaws.com"
    assert BedrockProvider(api_key=KEY).base_url == default_base_url("us-east-1")
    with pytest.raises(ConfigurationError):
        BedrockProvider(api_key=KEY, region="us-east-1.evil.example")
    with pytest.raises(ConfigurationError):
        BedrockProvider(api_key=KEY, base_url="http://example.com")  # key in the clear
    with pytest.raises(ConfigurationError):
        BedrockProvider(api_key=SecretStr("  "))
    assert fake_bedrock.FAKE_API_KEY not in repr(BedrockProvider(api_key=KEY))


def test_settings_reach_the_factory():
    settings = Settings.from_env(
        {
            "VANTHOR_PROVIDER": "bedrock",
            "VANTHOR_MODEL": MODEL,
            "VANTHOR_BEDROCK_REGION": "us-west-2",
            "AWS_BEARER_TOKEN_BEDROCK": fake_bedrock.FAKE_API_KEY,
            "VANTHOR_MAX_OUTPUT_TOKENS": "8192",
        }
    )
    assert settings.max_output_tokens == 8192
    provider = build_provider(settings.provider_config())
    assert isinstance(provider, BedrockProvider)
    assert provider.base_url == default_base_url("us-west-2")
    assert fake_bedrock.FAKE_API_KEY not in repr(settings)


def test_missing_key_and_bad_region_fail_at_startup():
    with pytest.raises(ConfigurationError, match="AWS_BEARER_TOKEN_BEDROCK"):
        build_provider(ProviderConfig(provider="bedrock", model=MODEL))
    with pytest.raises(ConfigurationError):
        Settings.from_env({"VANTHOR_BEDROCK_REGION": "nowhere"})


def test_the_key_variable_is_never_handed_to_a_plugin():
    assert reserved_variable("AWS_BEARER_TOKEN_BEDROCK")


# ===================================== with v0.8 (ADR-0024), after the merge of PR #98
def test_bedrock_is_a_provider_name_where_a_name_is_checked():
    # Settings.provider became a checked string in v0.8 (decisions 25 and 32).
    assert is_provider_name("bedrock") and provider_name("bedrock") == "bedrock"
    chat = Settings.from_env({"VANTHOR_CHAT_PROVIDER": "bedrock", "VANTHOR_CHAT_MODEL": MODEL})
    assert chat.for_chat().provider == "bedrock" and chat.for_chat().model == MODEL
    with pytest.raises(ConfigurationError, match="anthropic, bedrock, mock, ollama, router"):
        Settings.from_env({"VANTHOR_PROVIDER": "bedrok"})


def test_bedrock_is_a_route_of_a_chain_with_its_own_settings():
    config = ProviderConfig(
        provider="route_work",
        routes=(
            RouteConfig(provider="bedrock", model=MODEL, name="ergo"),
            RouteConfig(provider="mock", name="spare"),
        ),
        bedrock_api_key=KEY,
        bedrock_region="us-west-2",
    )
    chain = build_provider(config)
    assert isinstance(chain, RoutingProvider)
    ergo = chain.routes[0]
    assert isinstance(ergo.provider, BedrockProvider) and ergo.model == MODEL
    assert ergo.provider.base_url == default_base_url("us-west-2")
    # Without the key the chain is not built: found at startup, not at a call.
    with pytest.raises(ConfigurationError, match="AWS_BEARER_TOKEN_BEDROCK"):
        build_provider(config.model_copy(update={"bedrock_api_key": None}))


def test_bedrock_is_never_on_this_machine(tmp_path):
    """ADR-0024, section 4.9: hosted always, whatever its endpoint override
    says. So a workspace marked local-only starts no run with it."""
    settings = Settings.from_env(
        {
            "VANTHOR_PROVIDER": "bedrock",
            "VANTHOR_MODEL": MODEL,
            "VANTHOR_BEDROCK_BASE_URL": "http://127.0.0.1:9",
            "AWS_BEARER_TOKEN_BEDROCK": fake_bedrock.FAKE_API_KEY,
            "VANTHOR_DB_PATH": str(tmp_path / "vanthor.db"),
        }
    )
    assert not locality.on_this_machine(settings)
    assert locality.provider_refusal(settings) == ""  # not marked: nothing to refuse
    assert write_local_only(settings.database_path(), settings.scope(), True, actor="test")
    refusal = locality.provider_refusal(settings)
    assert "marked local-only" in refusal and "the provider bedrock" in refusal
    assert "Nothing was sent" in refusal
