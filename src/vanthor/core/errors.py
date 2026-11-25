"""Error hierarchy.

Every error VANTHOR raises deliberately derives from :class:`VanthorError` so
callers can distinguish harness failures from programming bugs. Each error has
a stable machine-readable ``code`` that is safe to put in events and logs.
"""

from __future__ import annotations


class VanthorError(Exception):
    """Base class for all deliberate VANTHOR errors."""

    code: str = "vanthor_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class ConfigurationError(VanthorError):
    code = "configuration_error"


class InvalidStateTransition(VanthorError):
    code = "invalid_state_transition"


class ProviderError(VanthorError):
    """A model provider failed.

    ``retryable`` marks transient failures (rate limits, timeouts, 5xx) that
    the runtime may retry within its retry budget.
    """

    code = "provider_error"

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class InvalidModelResponse(VanthorError):
    """The model returned something structurally unusable."""

    code = "invalid_model_response"


class ToolRegistrationError(VanthorError):
    code = "tool_registration_error"


class ToolExecutionError(VanthorError):
    """Raised *by tool handlers* for expected, user-meaningful failures
    (for example, division by zero). The message is returned to the model."""

    code = "tool_execution_error"
