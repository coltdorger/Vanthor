"""Validated application configuration (VAN-028).

Configuration comes from ``VANTHOR_*`` environment variables (optionally loaded
from a ``.env`` file by the caller) and is validated by Pydantic at startup, so
a typo fails immediately with a clear message instead of misbehaving later.
Secrets will never have defaults and will never be logged.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from vanthor.config.paths import DATABASE_FILE_NAME, STOP_FILE_NAME, default_data_dir
from vanthor.context.budget import (
    DEFAULT_MAX_CHARS,
    DEFAULT_MAX_KNOWLEDGE_CHARS,
    DEFAULT_MAX_MESSAGES,
    ContextBudget,
)
from vanthor.core.errors import ConfigurationError
from vanthor.gateway.accounting import PriceTable, load_price_table
from vanthor.gateway.adapter_support import normalize_base_url
from vanthor.gateway.anthropic import DEFAULT_BASE_URL as DEFAULT_ANTHROPIC_BASE_URL
from vanthor.gateway.anthropic import normalize_anthropic_base_url
from vanthor.gateway.bedrock import DEFAULT_REGION as DEFAULT_BEDROCK_REGION
from vanthor.gateway.bedrock import check_region, normalize_bedrock_base_url
from vanthor.gateway.embeddings import DEFAULT_EMBEDDING_TIMEOUT_SECONDS
from vanthor.gateway.factory import (
    PROVIDER_NAMES_SHOWN,
    ProviderConfig,
    RouteConfig,
    is_provider_name,
    load_chain,
    load_routes,
)
from vanthor.gateway.ollama import DEFAULT_BASE_URL, DEFAULT_TIMEOUT_SECONDS
from vanthor.gateway.openai_compat import Endpoint, endpoint_of, load_endpoints
from vanthor.gateway.routing import ROUTER_NAME, chain_of
from vanthor.memory.knowledge import (
    DEFAULT_CHUNK_CHARS,
    MAX_CHUNK_CHARS,
    MAX_EMBEDDING_MODEL_CHARS,
    MIN_CHUNK_CHARS,
)
from vanthor.memory.retrieval import DEFAULT_TOP_K
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope
from vanthor.runtime.execution import ExecutionLimits

ENV_PREFIX = "VANTHOR_"
# The same shape the plugin loader accepts. Written out here because config/
# sits below cli/ and beside plugins/, and has no reason to import it.
PLUGIN_MODULE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# Settings that are read from a variable without the VANTHOR_ prefix. A
# provider's API key keeps the name the provider's own tools and docs use, so
# there is one variable to set and one to rotate (ADR-0014).
UNPREFIXED_ENV = {
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    # The name AWS's own tools and docs use for a Bedrock API key.
    "bedrock_api_key": "AWS_BEARER_TOKEN_BEDROCK",
}


def env_name(field_name: str) -> str:
    """The environment variable a settings field is read from."""
    return UNPREFIXED_ENV.get(field_name, ENV_PREFIX + field_name.upper())


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    environment: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # One of the built-in words (mock, ollama, anthropic, bedrock, router),
    # ``compat_NAME`` for the endpoint NAME of the endpoints file (ADR-0024,
    # section 4.3), or ``route_NAME`` for the chain NAME of the routes file
    # (section 13.2). The shape is checked here. Whether the file has the
    # endpoint or the chain is checked when the file is read, which is
    # before any run starts. The default stays the mock: nothing leaves this
    # machine until a person names somewhere for it to go.
    provider: str = "mock"
    # None means "the provider's default". Only the mock has one; a real
    # provider reports a clear error when the model is missing (see
    # ProviderConfig.resolved_model), at the point a run actually needs it.
    model: str | None = Field(default=None, min_length=1)
    ollama_base_url: str = DEFAULT_BASE_URL
    # Read from ANTHROPIC_API_KEY. A SecretStr, so printing or logging the
    # settings shows asterisks. It has no default and is never written anywhere.
    anthropic_api_key: SecretStr | None = None
    # The override exists for tests and gateways. It must be https, except for
    # a local host, because every request carries the key.
    anthropic_base_url: str = DEFAULT_ANTHROPIC_BASE_URL
    # Read from AWS_BEARER_TOKEN_BEDROCK: a Bedrock API key (ADR-0023). A
    # SecretStr like the Anthropic key, with no default.
    bedrock_api_key: SecretStr | None = None
    # The AWS region whose Bedrock endpoint is called. A short-term key only
    # works in the region it was made in.
    bedrock_region: str = DEFAULT_BEDROCK_REGION
    # Overrides the endpoint the region implies. For tests and gateways.
    bedrock_base_url: str | None = None
    # The OpenAI-compatible endpoints: a JSON file of names and addresses,
    # and for each the NAME of the variable that holds its key. Never a key.
    # Read only when a provider or a route may name one of them.
    endpoints_file: Path | None = None
    # The most output tokens one model call may produce (``max_tokens`` on
    # the wire). One setting for every provider (ADR-0023 and ADR-0024,
    # decision 42, defined it identically). Models whose reasoning is
    # always on (Amazon's Ergo) spend part of it thinking.
    max_output_tokens: int = Field(default=1024, ge=1, le=131_072)
    # How long one model call may take. The execution-wide timeout_seconds
    # below still bounds the whole run.
    provider_timeout_seconds: float = Field(default=DEFAULT_TIMEOUT_SECONDS, gt=0, le=600)
    allowed_tools: tuple[str, ...] = ("calculator",)
    max_iterations: int = Field(default=8, ge=1, le=100)
    max_tool_calls: int = Field(default=16, ge=0, le=500)
    timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    max_total_tokens: int | None = Field(default=None, gt=0)
    # How many times one model invocation may be retried after a retryable
    # provider error. With the router, each retry goes to the next route.
    max_provider_retries: int = Field(default=1, ge=0, le=5)
    # A JSON file listing the router's routes and the named chains. Read only
    # when the provider is the router or a chain.
    routes_file: Path | None = None
    # --- Routes by purpose (ADR-0024, section 13).
    # What the assistant (`vanthor chat`, slice 4) asks instead of
    # VANTHOR_PROVIDER and VANTHOR_MODEL. Unset, it uses what `vanthor run`
    # uses. Usually a chain: VANTHOR_CHAT_PROVIDER=route_chat.
    chat_provider: str | None = None
    chat_model: str | None = Field(default=None, min_length=1)
    # The most characters one turn of `vanthor chat` sends: instructions
    # aside, everything (pinned notes, summaries, what was retrieved,
    # reports, status and the recent turns). VANTHOR does not know a model's
    # context window, so this has to be set below it. The default is far
    # below any window worth using: a small request is faster and cheaper
    # on every turn (ADR-0024, section 14.2).
    chat_context_chars: int = Field(default=48_000, ge=4_000, le=2_000_000)
    # How long a named chain waits for the first event of a streamed answer
    # before it leaves that route for the next one. Only chains use it, only
    # for a streamed request, and only until the first event: an answer that
    # began is never cut by it. It is inside provider_timeout_seconds and
    # never extends it. 10 is a starting guess, to be set from measurements.
    first_event_seconds: float = Field(default=10.0, gt=0, le=600)
    # A JSON file of per-model prices. Without one, costs are reported as unknown.
    price_table: Path | None = None
    # Stop a run once its cost passes this amount, in the price table's currency.
    max_cost: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    # --- Persistent sessions (ADR-0016).
    # Whose data this process reads and writes. Every stored record carries
    # both, and no query crosses them. They are identifiers, not credentials:
    # deciding who may use which one is authentication, which is v0.4.
    user_id: str = Field(default="local", pattern=IDENTIFIER_PATTERN)
    workspace_id: str = Field(default="personal", pattern=IDENTIFIER_PATTERN)
    # Off by default: nothing is written to disk unless the user asks, here
    # or with `vanthor run --save`.
    persist_sessions: bool = False
    # Where the database lives: db_path if set, otherwise vanthor.db inside
    # data_dir, otherwise inside the platform's per-user data directory.
    data_dir: Path | None = None
    db_path: Path | None = None
    # How much conversation one model request may carry. Whole turns are
    # dropped from the old end of a resumed history to stay within both.
    max_context_messages: int = Field(default=DEFAULT_MAX_MESSAGES, ge=1)
    max_context_chars: int = Field(default=DEFAULT_MAX_CHARS, ge=1)
    # --- Project knowledge (ADR-0017).
    # Whether `vanthor run` looks up stored knowledge for its objective. On by
    # default, and it does nothing until something has been stored with
    # `vanthor knowledge add`: storing is the opt-in. `--no-knowledge` or
    # false here turns the lookup off.
    knowledge: bool = True
    # How many chunks retrieval may return for one objective.
    knowledge_top_k: int = Field(default=DEFAULT_TOP_K, ge=1, le=20)
    # How much retrieved text one model request may carry. It is taken out of
    # max_context_chars, not added to it. 0 retrieves but sends nothing.
    max_knowledge_chars: int = Field(default=DEFAULT_MAX_KNOWLEDGE_CHARS, ge=0)
    # The largest chunk `vanthor knowledge add` makes, in characters.
    knowledge_chunk_chars: int = Field(
        default=DEFAULT_CHUNK_CHARS, ge=MIN_CHUNK_CHARS, le=MAX_CHUNK_CHARS
    )
    # The largest file `vanthor knowledge add` accepts, in bytes.
    knowledge_max_file_bytes: int = Field(default=1024 * 1024, ge=1, le=16 * 1024 * 1024)
    # Setting an embedding model turns the semantic layer on: chunks are
    # embedded when they are added and the objective when a run retrieves.
    # The model is asked for at ollama_base_url. Unset means lexical only.
    embedding_model: str | None = Field(
        default=None, min_length=1, max_length=MAX_EMBEDDING_MODEL_CHARS
    )
    embedding_timeout_seconds: float = Field(
        default=DEFAULT_EMBEDDING_TIMEOUT_SECONDS, gt=0, le=600
    )
    # --- Plugins, policy and audit (ADR-0018).
    # Top-level Python packages that may be offered as plugins, besides the
    # ones installed distributions advertise. Naming a package here makes it
    # *available*. It is not imported until a person enables it in a
    # workspace with `vanthor plugins enable`.
    plugin_modules: tuple[str, ...] = ()
    # Where an enabled plugin's code runs (ADR-0019). "process": in a child
    # process of its own, which is the default and what the security
    # documentation describes. "in_process": inside VANTHOR's own process,
    # where the plugin can read the provider's API key and a tool that hangs
    # can't be ended. That mode exists for debugging a plugin and for tests.
    plugin_isolation: Literal["process", "in_process"] = "process"
    # Whether `vanthor run` records security decisions in the audit log even
    # in a workspace with no stored policy. A workspace that has one (after
    # the first `plugins enable` or `policy` change) is always recorded, and
    # there is no setting that turns that off.
    audit: bool = False
    # --- Spending limits, stopping and secrets (ADR-0018, slice 2).
    # Whether `vanthor run` writes each run's token usage and cost to the
    # usage ledger even in a workspace with no budget. A workspace that has
    # a budget (`vanthor budget set`) is always recorded: the budget is
    # computed from the ledger.
    record_usage: bool = False
    # The emergency stop file. While anything exists at this path, no run
    # starts and every running one ends before its next model or tool call.
    # Unset means a file named STOP next to the database.
    stop_file: Path | None = None
    # --- Forge (ADR-0022, slice 3). Whether an engineering assignment may
    # run at all: whether approving one queues a task, whether a plan can be
    # approved, whether the worker builds the file tools for a stage's task,
    # and whether an agent or a policy rule can name one of the four file
    # tools. **Off by default, and it stays off until the founder confirms
    # decision 7 of ADR-0022** ("a model gets file tools at all"). With it
    # off every `vanthor forge` command of slices 1 and 2 works as before,
    # and nothing runs from an approval. Switching it on is not enough for a
    # write: the tools must also be given to the agent, allowed by the
    # workspace's policy and named in VANTHOR_ALLOWED_TOOLS, and
    # `repo_write` approved for the coder beforehand.
    forge_runs: bool = False
    # The Claude Code coder bridge (ADR-0026, section 8, founder decision of
    # 2026-12-11). The absolute path of the Claude Code CLI on this machine.
    # **Unset by default, and nothing starts it while it is unset.** It is
    # used only for the coder's stage of an approved assignment on the
    # sandbox repository, for an agent whose provider is ``claude_code``,
    # and only where VANTHOR_FORGE_RUNS is set too. The path is checked when
    # a run is about to start (absolute, a file, an .exe on Windows, outside
    # the checkout and VANTHOR's data directory).
    claude_code_path: str | None = Field(default=None, min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _max_cost_needs_prices(self) -> Self:
        if self.max_cost is not None and self.price_table is None:
            # Without prices every cost is unknown, and an unknown cost stops a
            # run that has a cost limit. Say so now instead of after one call.
            raise ValueError("VANTHOR_MAX_COST needs VANTHOR_PRICE_TABLE: no prices are known")
        return self

    @field_validator("provider", "chat_provider")
    @classmethod
    def _check_provider(cls, value: str | None) -> str | None:
        if value is not None and not is_provider_name(value):
            raise ValueError(f"expected one of {PROVIDER_NAMES_SHOWN}")
        return value

    @model_validator(mode="after")
    def _chain_needs_routes_file(self) -> Self:
        for name in (self.provider, self.chat_provider):
            if name is not None and chain_of(name) is not None and self.routes_file is None:
                # A chain exists only in the routes file. Said now, like a
                # cost limit without prices, instead of at the first call.
                raise ValueError(
                    f"the provider {name} needs VANTHOR_ROUTES_FILE: no chain is known"
                )
        return self

    @model_validator(mode="after")
    def _endpoint_needs_endpoints_file(self) -> Self:
        for name in (self.provider, self.chat_provider):
            if name is not None and endpoint_of(name) is not None and self.endpoints_file is None:
                # An endpoint exists only in the endpoints file: there is no
                # default address a text could be sent to by a typing error.
                raise ValueError(
                    f"the provider {name} needs VANTHOR_ENDPOINTS_FILE: no endpoint is known"
                )
        return self

    @model_validator(mode="after")
    def _first_event_bound_is_inside_the_deadline(self) -> Self:
        # The bound is one timer inside the request's own deadline. At or
        # past that deadline it can never fire: the chain would leave a dead
        # host only after the whole provider timeout, which is the wait the
        # bound exists to shorten, and nothing would say so. Refused, and
        # only where a chain is named: no other provider is handed the bound,
        # so a short provider timeout without a chain stays valid (ADR-0024,
        # decision 31).
        uses_chain = any(
            name is not None and chain_of(name) is not None
            for name in (self.provider, self.chat_provider)
        )
        if uses_chain and self.first_event_seconds >= self.provider_timeout_seconds:
            raise ValueError(
                f"VANTHOR_FIRST_EVENT_SECONDS ({self.first_event_seconds:g}) must be less than "
                f"VANTHOR_PROVIDER_TIMEOUT_SECONDS ({self.provider_timeout_seconds:g}): "
                "a chain's wait for the first event is inside the request's deadline, "
                "and at or past it the chain would never leave a silent route early"
            )
        return self

    @field_validator("plugin_modules")
    @classmethod
    def _check_plugin_modules(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for name in value:
            if PLUGIN_MODULE_PATTERN.fullmatch(name) is None:
                raise ValueError(
                    f"{name!r} is not a top-level Python package name (one identifier, no dots)"
                )
        return value

    @field_validator("ollama_base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        # Validated at startup so a typo fails here, not on the first model call.
        return normalize_base_url(value)

    @field_validator("anthropic_base_url")
    @classmethod
    def _check_anthropic_base_url(cls, value: str) -> str:
        return normalize_anthropic_base_url(value)

    @field_validator("bedrock_region")
    @classmethod
    def _check_bedrock_region(cls, value: str) -> str:
        return check_region(value)

    @field_validator("bedrock_base_url")
    @classmethod
    def _check_bedrock_base_url(cls, value: str | None) -> str | None:
        return None if value is None else normalize_bedrock_base_url(value)

    def provider_config(self) -> ProviderConfig:
        return ProviderConfig(
            provider=self.provider,
            model=self.model,
            ollama_base_url=self.ollama_base_url,
            anthropic_api_key=self.anthropic_api_key,
            anthropic_base_url=self.anthropic_base_url,
            bedrock_api_key=self.bedrock_api_key,
            bedrock_region=self.bedrock_region,
            bedrock_base_url=self.bedrock_base_url,
            timeout_seconds=self.provider_timeout_seconds,
            routes=self.routes(),
            endpoints=self.endpoints(),
            # Only a chain is handed the bound: the unnamed router and every
            # provider called directly behave as before (decision 19).
            first_event_seconds=(
                self.first_event_seconds if chain_of(self.provider) is not None else None
            ),
        )

    def endpoints(self) -> tuple[Endpoint, ...]:
        """The endpoints the selected provider may use.

        Empty unless the provider is an endpoint, the router or a chain
        (whose routes may name one): a run with the mock provider never
        opens the file, so a mistake in it can't stop such a run. Raises
        :class:`ConfigurationError` when the file can't be read or holds a
        key.
        """
        if self.endpoints_file is None:
            return ()
        uses = (
            endpoint_of(self.provider) is not None
            or self.provider == ROUTER_NAME
            or chain_of(self.provider) is not None
        )
        return load_endpoints(self.endpoints_file) if uses else ()

    def routes(self) -> tuple[RouteConfig, ...]:
        """The routes of the selected provider: the router's, or one chain's.

        Empty unless the router or a chain is the selected provider. Raises
        :class:`ConfigurationError` when the routes file can't be read or
        does not have the chain.
        """
        if self.routes_file is None:
            return ()
        if self.provider == ROUTER_NAME:
            return load_routes(self.routes_file)
        chain = chain_of(self.provider)
        if chain is not None:
            return load_chain(self.routes_file, chain)
        return ()

    def for_chat(self) -> Settings:
        """These settings as the assistant uses them (ADR-0024, section 13.2).

        ``VANTHOR_CHAT_PROVIDER`` and ``VANTHOR_CHAT_MODEL`` replace the
        provider and the model. With neither set this is ``self``: the
        assistant asks what ``vanthor run`` asks. A chat provider without a
        chat model does **not** inherit ``VANTHOR_MODEL``: that name belongs
        to the other provider, and sending it to this one would fail late
        with "model not found" or, worse, work with a model nobody chose.
        """
        if self.chat_provider is None and self.chat_model is None:
            return self
        if self.chat_provider is None:
            return self.model_copy(update={"model": self.chat_model})
        return self.model_copy(update={"provider": self.chat_provider, "model": self.chat_model})

    def prices(self) -> PriceTable:
        """The configured price table, or an empty one (every cost unknown)."""
        return PriceTable() if self.price_table is None else load_price_table(self.price_table)

    def scope(self) -> Scope:
        """The storage scope every session call of this process is limited to."""
        return Scope(user_id=self.user_id, workspace_id=self.workspace_id)

    def database_path(self, environ: Mapping[str, str] | None = None) -> Path:
        """The session database file, as an absolute path. Nothing is created."""
        if self.db_path is not None:
            path = self.db_path
        else:
            path = (self.data_dir or default_data_dir(environ)) / DATABASE_FILE_NAME
        return path.expanduser().absolute()

    def stop_file_path(self, environ: Mapping[str, str] | None = None) -> Path:
        """Where the emergency stop file is looked for. Nothing is created."""
        if self.stop_file is not None:
            return self.stop_file.expanduser().absolute()
        return self.database_path(environ).parent / STOP_FILE_NAME

    def context_budget(self) -> ContextBudget:
        return ContextBudget(
            max_messages=self.max_context_messages,
            max_chars=self.max_context_chars,
            max_knowledge_chars=self.max_knowledge_chars,
        )

    def limits(self) -> ExecutionLimits:
        return ExecutionLimits(
            max_iterations=self.max_iterations,
            max_tool_calls=self.max_tool_calls,
            timeout_seconds=self.timeout_seconds,
            max_total_tokens=self.max_total_tokens,
            max_provider_retries=self.max_provider_retries,
            max_cost=self.max_cost,
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        raw: dict[str, object] = {}
        for field_name in cls.model_fields:
            value = env.get(env_name(field_name))
            if value is None or value == "":
                continue
            if field_name in {"allowed_tools", "plugin_modules"}:
                raw[field_name] = tuple(t.strip() for t in value.split(",") if t.strip())
            else:
                raw[field_name] = value
        try:
            return cls.model_validate(raw)
        except ValidationError as exc:
            # A whole-settings check has no field location: its message names
            # the variables itself.
            problems = "; ".join(
                f"{env_name(str(e['loc'][0]))}: {e['msg']}" if e["loc"] else e["msg"]
                for e in exc.errors()
            )
            raise ConfigurationError(f"invalid configuration: {problems}") from exc
