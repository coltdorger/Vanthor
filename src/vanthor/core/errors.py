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
        route: str | None = None,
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
        # The route of a named chain that was asked (``chat/fast``), so that
        # a lost call's ledger line says which route lost it (ADR-0024, 13.4).
        self.route = route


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


class BudgetExceeded(VanthorError):
    """A run was not admitted: the workspace's spending budget has no room for
    it, or the budget can't be evaluated for it (ADR-0018, slice 2).

    Raised before any model call. The message holds amounts, periods and
    counts, never conversation text.
    """

    code = "workspace_budget"


class AgentBudgetExceeded(BudgetExceeded):
    """A run was not admitted because its *agent's* own budget has no room
    for it, or can't be evaluated for it (ADR-0020, slice 4).

    A kind of :class:`BudgetExceeded`, so whatever refuses to start a run
    for the one refuses it for the other. Its code is its own because what
    follows differs: a workspace budget with no room holds every agent, and
    an agent's holds only that agent.
    """

    code = "agent_budget"

    def __init__(self, message: str, *, agent_id: str = "") -> None:
        super().__init__(message)
        # Whose budget refused. A delegated run is counted against two
        # agents (ADR-0021, 15.4), and what follows a refusal depends on
        # which of them it was: said here, by the check that refused, so
        # that nobody has to work it out afterwards.
        self.agent_id = agent_id


class AssignmentBudgetExceeded(BudgetExceeded):
    """A run was not admitted because the engineering assignment it is a
    stage of has reached the cost limit a person stored with it (ADR-0022,
    section 18: the limit holds over every run of the assignment).

    A kind of :class:`BudgetExceeded`, with a code of its own because what
    follows differs: this refusal does not pass by itself (no day ends for
    it), so the task is not handed back to wait. Its assignment fails.
    """

    code = "forge_cost_limit"


class AssignmentBudgetHeld(BudgetExceeded):
    """A run was not admitted because another run of the same engineering
    assignment holds what is left of its cost limit as a reservation that
    has not been settled and has not expired (ADR-0022, section 18.12, M1).

    Nothing was spent beyond the limit, and nobody knows yet whether
    anything will be: the reservation is an upper bound of a run that is
    still taken to be alive. So this refusal passes by itself (the run
    settles, or its reservation expires), and the task is handed back to
    wait. It never fails an assignment.
    """

    code = "forge_cost_held"


class SecretUnavailable(VanthorError):
    """A secret a tool asked for is not available to it (ADR-0018, slice 2).

    The message names the secret, never a value and never the environment
    variable it is mapped to.
    """

    code = "secret_unavailable"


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
