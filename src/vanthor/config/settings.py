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

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vanthor.core.errors import ConfigurationError
from vanthor.runtime.execution import ExecutionLimits

ENV_PREFIX = "VANTHOR_"


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    environment: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    provider: Literal["mock"] = "mock"  # real providers arrive in v0.2
    model: str = Field(default="mock-arithmetic-1", min_length=1)
    allowed_tools: tuple[str, ...] = ("calculator",)
    max_iterations: int = Field(default=8, ge=1, le=100)
    max_tool_calls: int = Field(default=16, ge=0, le=500)
    timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    max_total_tokens: int | None = Field(default=None, gt=0)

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
