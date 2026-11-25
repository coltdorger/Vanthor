"""``CliBridgeProvider``: a ModelProvider backed by a coding-agent CLI (ADR-0015).

EXPERIMENTAL and off by default. See the package README.

It follows the provider contract (ADR-0011) like any adapter: it translates at
the edge, classifies failures without retrying them, generates tool-call IDs,
bounds time and output size, and lets nothing but ``ProviderError`` and
``InvalidModelResponse`` escape ``complete()``.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Mapping, Sequence

from vanthor.core.errors import (
    ConfigurationError,
    InvalidModelResponse,
    ProviderError,
    VanthorError,
)
from vanthor.gateway.adapter_support import new_tool_call_id
from vanthor.gateway.provider import ModelRequest, ModelResponse
from vanthor_cli_bridge.backends import BACKENDS, Backend
from vanthor_cli_bridge.process import CliSpawnError, CliTimeout, build_environment, run_cli
from vanthor_cli_bridge.protocol import parse_reply, render_prompt

DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
# Claude Code refuses more than 10 MB on stdin. Stay far below that.
MAX_PROMPT_BYTES = 2 * 1024 * 1024
# The model name a caller passes to mean "whatever the CLI is configured to use".
CLI_DEFAULT_MODEL = "default"

_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")


class CliBridgeProvider:
    """Complete requests by running ``claude`` or ``codex`` once per call.

    ``command`` replaces the lookup of the CLI on ``PATH`` with an explicit
    program (one or more leading argv items). The fixed flags are appended to
    it either way. Tests use it to run a fake CLI.

    A backend whose tool isolation is not verified (currently ``codex``) is
    refused unless ``accept_unverified_tool_isolation=True`` is passed.
    """

    def __init__(
        self,
        backend: str | Backend,
        *,
        command: Sequence[str] | None = None,
        accept_unverified_tool_isolation: bool = False,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        id_factory: Callable[[], str] = new_tool_call_id,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        if isinstance(backend, str):
            if backend not in BACKENDS:
                raise ConfigurationError(
                    f"unknown CLI bridge backend {backend!r} (expected one of {sorted(BACKENDS)})"
                )
            backend = BACKENDS[backend]()
        if not backend.tool_isolation_verified and not accept_unverified_tool_isolation:
            raise ConfigurationError(
                f"the {backend.name} backend is refused by default: it is not verified that "
                f"all of the CLI's own tools are off. {backend.tool_isolation_gap}. "
                "Pass accept_unverified_tool_isolation=True (runner: "
                "--accept-unverified-tool-isolation) to use it anyway"
            )
        if timeout_seconds <= 0:
            raise ConfigurationError("the CLI bridge timeout must be greater than 0")
        if max_output_bytes <= 0:
            raise ConfigurationError("the CLI bridge output limit must be greater than 0")
        if command is not None and not (command and all(command)):
            raise ConfigurationError("the CLI bridge command must not be empty")
        self._backend = backend
        self._command = tuple(command) if command is not None else None
        self._timeout = float(timeout_seconds)
        self._max_output_bytes = max_output_bytes
        self._id_factory = id_factory
        self._environ = environ

    @property
    def name(self) -> str:
        return f"cli-bridge-{self._backend.name}"

    async def complete(self, request: ModelRequest) -> ModelResponse:
        try:
            return await self._complete(request)
        except VanthorError:
            raise
        except Exception as exc:
            # "Adapters never leak raw exceptions" (ADR-0011). Reaching this
            # means a bug in the bridge, which a retry would only hit again.
            raise ProviderError(
                f"{self.name} failed unexpectedly ({type(exc).__name__})", retryable=False
            ) from exc

    async def _complete(self, request: ModelRequest) -> ModelResponse:
        backend = self._backend
        model = None if request.model == CLI_DEFAULT_MODEL else request.model
        if model is not None and not _MODEL_NAME.fullmatch(model):
            raise ProviderError(f"{self.name}: {model!r} is not a usable model name")
        prompt = render_prompt(request).encode("utf-8")
        if len(prompt) > MAX_PROMPT_BYTES:
            raise ProviderError(
                f"{self.name}: the request is larger than the {MAX_PROMPT_BYTES}-byte prompt limit"
            )

        try:
            result = await run_cli(
                self._resolve_command(),
                backend.arguments(model),
                stdin=prompt,
                env=build_environment(backend.environment, environ=self._environ),
                timeout_seconds=self._timeout,
                max_stdout_bytes=self._max_output_bytes,
            )
        except CliTimeout as exc:
            raise ProviderError(
                f"the {backend.name} CLI did not finish within {self._timeout:g}s and was stopped",
                retryable=True,
                # The prompt was sent, so work may have been done and billed.
                unmetered=True,
            ) from exc
        except CliSpawnError as exc:
            raise ProviderError(
                f"the {backend.name} CLI could not be started ({exc})", retryable=False
            ) from exc
        if result.stdout_truncated:
            raise InvalidModelResponse(
                f"the {backend.name} CLI's output exceeded the {self._max_output_bytes}-byte limit"
            )

        output = backend.interpret(result)
        message, stop_reason = parse_reply(output.text, self._id_factory)
        return ModelResponse(
            message=message,
            stop_reason=stop_reason,
            usage=output.usage,
            # The model that was asked for, never a name from the CLI's output:
            # the name selects the price (ADR-0011 amendment, ADR-0012).
            model=request.model,
        )

    def _resolve_command(self) -> tuple[str, ...]:
        if self._command is not None:
            return self._command
        backend = self._backend
        # Looked up on the same PATH the child will be given.
        search_path = None if self._environ is None else self._environ.get("PATH", "")
        path = shutil.which(backend.executable, path=search_path)
        # A relative result means it was found in the current directory, which
        # Windows searches before PATH. Whatever happens to be lying in the
        # directory VANTHOR was started from must not be run as the CLI.
        if path is None or not os.path.isabs(path):
            raise ProviderError(
                f"the {backend.executable!r} command was not found on PATH. "
                f"To use this backend, {backend.install_hint}",
                retryable=False,
            )
        return (path,)
