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

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        unmetered: bool = False,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        # True when the request reached the provider and the answer was lost
        # (a read timeout, a connection cut after sending). The provider may
        # have done, and billed, work whose token counts nobody saw, so the
        # runtime records the attempt as unmetered instead of as free
        # (ADR-0012). False when no work can have happened: the connection
        # was refused, or the provider answered with an error status.
        self.unmetered = unmetered
        # Who was asked, when the caller would not otherwise know. A router
        # fills these in so a lost call is priced as the route's model.
        self.provider = provider
        self.model = model


class InvalidModelResponse(VanthorError):
    """The model returned something structurally unusable."""

    code = "invalid_model_response"


class AccountingError(VanthorError):
    """Usage or cost accounting could not record a call (ADR-0012)."""

    code = "accounting_error"


class ToolRegistrationError(VanthorError):
    code = "tool_registration_error"


class ToolExecutionError(VanthorError):
    """Raised *by tool handlers* for expected, user-meaningful failures
    (for example, division by zero). The message is returned to the model."""

    code = "tool_execution_error"


class StorageError(VanthorError):
    """Durable storage could not be read or written (ADR-0016).

    The message never quotes stored content: that is conversation text, and
    an error message ends up in events and on a terminal.
    """

    code = "storage_error"


class SessionConflict(StorageError):
    """A session changed between the moment a run loaded it and the moment
    the run tried to save its turn."""

    code = "session_conflict"


class PolicyConflict(StorageError):
    """A workspace policy changed between the moment a command read it and the
    moment the command tried to store its change (ADR-0018)."""

    code = "policy_conflict"


class PluginError(VanthorError):
    """A plugin can't be used: its manifest is invalid, it is not the plugin
    that was approved, or what it registered is not what it declared
    (ADR-0018).

    ``message`` is the harness's own sentence and is safe to record. Text
    that came from the plugin (the message of an exception it raised) goes in
    ``detail``: a person at the terminal is shown it, and nothing stores it.
    """

    code = "plugin_error"

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


class EmbeddingError(VanthorError):
    """An embedding could not be computed (ADR-0017).

    Raised by an embedder when its backend is unreachable or answers with
    something unusable. Retrieval treats it as "no semantic layer this time"
    and continues with lexical search. The message never quotes the text that
    was being embedded.
    """

    code = "embedding_error"
