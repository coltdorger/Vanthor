"""Validated application configuration (VAN-028).

Configuration comes from ``VANTHOR_*`` environment variables (optionally loaded
from a ``.env`` file by the caller) and is validated by Pydantic at startup, so
a typo fails immediately with a clear message instead of misbehaving later.
Secrets will never have defaults and will never be logged.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from vanthor.core.errors import ConfigurationError
from vanthor.gateway.factory import ProviderConfig
from vanthor.gateway.ollama import DEFAULT_BASE_URL, DEFAULT_TIMEOUT_SECONDS, normalize_base_url
from vanthor.runtime.execution import ExecutionLimits

ENV_PREFIX = "VANTHOR_"


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    environment: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    provider: Literal["mock", "ollama"] = "mock"
    # None means "the provider's default". Only the mock has one; a real
    # provider reports a clear error when the model is missing (see
    # ProviderConfig.resolved_model), at the point a run actually needs it.
    model: str | None = Field(default=None, min_length=1)
    ollama_base_url: str = DEFAULT_BASE_URL
    # How long one model call may take. The execution-wide timeout_seconds
    # below still bounds the whole run.
    provider_timeout_seconds: float = Field(default=DEFAULT_TIMEOUT_SECONDS, gt=0, le=600)
    allowed_tools: tuple[str, ...] = ("calculator",)
    max_iterations: int = Field(default=8, ge=1, le=100)
    max_tool_calls: int = Field(default=16, ge=0, le=500)
    timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    max_total_tokens: int | None = Field(default=None, gt=0)

    @field_validator("ollama_base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        # Validated at startup so a typo fails here, not on the first model call.
        return normalize_base_url(value)

    def provider_config(self) -> ProviderConfig:
        return ProviderConfig(
            provider=self.provider,
            model=self.model,
            ollama_base_url=self.ollama_base_url,
            timeout_seconds=self.provider_timeout_seconds,
        )

    def limits(self) -> ExecutionLimits:
        return ExecutionLimits(
            max_iterations=self.max_iterations,
            max_tool_calls=self.max_tool_calls,
            timeout_seconds=self.timeout_seconds,
            max_total_tokens=self.max_total_tokens,
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        raw: dict[str, object] = {}
        for field_name in cls.model_fields:
            value = env.get(ENV_PREFIX + field_name.upper())
            if value is None or value == "":
                continue
            if field_name == "allowed_tools":
                raw[field_name] = tuple(t.strip() for t in value.split(",") if t.strip())
            else:
                raw[field_name] = value
        try:
            return cls.model_validate(raw)
        except ValidationError as exc:
            problems = "; ".join(
                f"{ENV_PREFIX}{str(e['loc'][0]).upper()}: {e['msg']}" for e in exc.errors()
            )
            raise ConfigurationError(f"invalid configuration: {problems}") from exc
