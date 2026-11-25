"""The agent runtime and its bounded iterative loop (VAN-015, VAN-016).

One call to :meth:`AgentRuntime.run` drives one execution:

1. Create an execution record and enter ``RUNNING``.
2. Loop, bounded by iteration, tool-call, token, cost and wall-clock limits:
   a. Assemble context (``ContextBuilder``).
   b. Invoke the provider, with controlled retries for transient errors.
   c. Validate the normalized response.
   d. If the model requested tools, enter ``AWAITING_TOOL`` and, for each call:
      reject duplicate IDs, validate name and arguments, evaluate the
      permission policy, request approval if needed, execute with a timeout,
      and capture the result or error.
   e. Append the tool results to context and return to ``RUNNING``.
   f. Otherwise, take the text as the final answer and enter ``COMPLETED``.
3. Every step is emitted as a structured event; the record is returned.

Design notes:

* **The model is untrusted.** Every response is checked, and a bad tool call
  becomes an error *result* the model can recover from. Only harness-level
  failures (provider down, malformed response, limits) end an execution.
* **Every exit path goes through** :meth:`_finish`, so the execution always
  lands in exactly one terminal state with a matching event.
* **Streaming changes how a response arrives, not what happens to it.** With
  ``stream=True`` and a provider that can stream, step 2b consumes the stream
  and emits ``model.delta`` events as text arrives. The stream is folded into
  the same ``ModelResponse`` ``complete()`` returns, so steps 2c to 2f are one
  code path either way (ADR-0013).
"""

from __future__ import annotations

import asyncio
import contextlib
import json

from vanthor.context.builder import ContextBuilder
from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import Message, ToolCall, ToolResult
from vanthor.gateway.accounting import PriceTable, format_money
from vanthor.gateway.provider import ModelProvider, ModelRequest, ModelResponse, StopReason
from vanthor.gateway.streaming import StreamAccumulator, StreamingModelProvider, TextDelta
from vanthor.observability.events import Event, EventBus, EventType
from vanthor.runtime.execution import (
    CancellationToken,
    Execution,
    ExecutionLimits,
    new_id,
)
from vanthor.runtime.state import ExecutionState
from vanthor.security.policy import (
    ApprovalRequest,
    Approver,
    Decision,
    DenyingApprover,
    PermissionPolicy,
    PolicyDecision,
    PolicyRequest,
)
from vanthor.tools.base import ToolContext
from vanthor.tools.registry import ToolRegistry

_S = ExecutionState


class _Terminate(Exception):
    """Internal signal: end the execution in ``state``."""

    def __init__(self, state: ExecutionState, code: str, message: str) -> None:
        super().__init__(message)
        self.state, self.code, self.message = state, code, message


class AgentRuntime:
    def __init__(
        self,
        *,
        provider: ModelProvider,
        registry: ToolRegistry,
        policy: PermissionPolicy,
        model: str = "default",
        limits: ExecutionLimits | None = None,
        approver: Approver | None = None,
        context: ContextBuilder | None = None,
        events: EventBus | None = None,
        prices: PriceTable | None = None,
        stream: bool = False,
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._policy = policy
        self._model = model
        self._limits = limits or ExecutionLimits()
        self._approver = approver or DenyingApprover()
        self._context = context or ContextBuilder()
        self.events = events or EventBus()
        # No table means no prices are known, so costs are reported as unknown.
        self._prices = prices or PriceTable()
        # Ask for streamed responses when the provider can stream. A provider
        # that can't is called with complete(), exactly as without this flag.
        self._stream = stream
        self._sequence: dict[str, int] = {}

    # ================================================================ public API
    async def run(
        self,
        objective: str,
        *,
        agent_id: str = "default",
        session_id: str | None = None,
        user_id: str = "local",
        workspace_id: str = "personal",
        tools: frozenset[str] | None = None,
        limits: ExecutionLimits | None = None,
        cancel: CancellationToken | None = None,
    ) -> Execution:
        """Run one objective to a terminal state. Never raises for runtime
        failures; inspect ``execution.state`` and ``execution.error_code``."""
        if not objective.strip():
            raise ValueError("objective must not be empty")
        available = frozenset(self._registry.names()) if tools is None else tools
        execution = Execution(
            objective=objective,
            agent_id=agent_id,
            session_id=session_id or new_id("ses"),
            user_id=user_id,
            workspace_id=workspace_id,
            model=self._model,
            provider=self._provider.name,
            available_tools=available,
            limits=limits or self._limits,
            cost=self._prices.cost_of(()),
        )
        token = cancel or CancellationToken()
        self._emit(
            execution,
            EventType.EXECUTION_CREATED,
            session_id=execution.session_id,
            agent_id=agent_id,
            objective=objective,
            tools=sorted(available),
            limits=execution.limits.model_dump(mode="json"),
        )
        execution.messages.append(Message.user(objective))
        self._transition(execution, _S.RUNNING)

        try:
            async with asyncio.timeout(execution.limits.timeout_seconds) as deadline:
                await self._loop(execution, token)
        except _Terminate as stop:
            self._finish(execution, stop.state, stop.code, stop.message)
        except TimeoutError:
            if not deadline.expired():  # a TimeoutError from deeper code is a bug
                raise
            self._limit(execution, "timeout", f"{execution.limits.timeout_seconds:g}s")
            self._finish(
                execution,
                _S.TIMED_OUT,
                "timeout",
                f"execution exceeded {execution.limits.timeout_seconds:g}s",
            )
        except asyncio.CancelledError:
            self._finish(execution, _S.CANCELLED, "cancelled", "task cancelled")
            raise
        finally:
            self._sequence.pop(execution.id, None)
        return execution

    def run_sync(self, objective: str, **kwargs: object) -> Execution:
        """Convenience wrapper for synchronous callers such as the CLI."""
        return asyncio.run(self.run(objective, **kwargs))  # type: ignore[arg-type]

    # ================================================================ the loop
    async def _loop(self, execution: Execution, cancel: CancellationToken) -> None:
        limits = execution.limits
        while True:
            self._check_cancel(execution, cancel)
            if execution.iterations >= limits.max_iterations:
                self._limit(execution, "max_iterations", str(limits.max_iterations))
                raise _Terminate(
                    _S.BUDGET_EXHAUSTED,
                    "max_iterations",
                    f"reached the maximum of {limits.max_iterations} iterations",
                )
            execution.iterations += 1

            response = await self._invoke_model(execution, cancel)
            execution.messages.append(response.message)
            self._check_tokens(execution)
            self._check_cost(execution)
            self._check_cancel(execution, cancel)

            calls = response.message.tool_calls
            if not calls:
                text = (response.message.text or "").strip()
                if response.stop_reason is StopReason.MAX_TOKENS:
                    # A cut-off answer is not a finished answer: never report it
                    # as COMPLETED.
                    raise _Terminate(
                        _S.FAILED,
                        "output_truncated",
                        "the model hit its output token limit before finishing",
                    )
                if not text:
                    raise _Terminate(
                        _S.FAILED, InvalidModelResponse.code, "model returned no text and no tools"
                    )
                execution.result = text
                self._finish(execution, _S.COMPLETED)
                return

            self._transition(execution, _S.AWAITING_TOOL)
            results = [await self._handle_tool_call(execution, call) for call in calls]
            execution.messages.append(Message.tool(tuple(results)))
            self._emit(execution, EventType.CONTEXT_APPENDED, count=len(results))
            self._transition(execution, _S.RUNNING)

    # ================================================================ model
    async def _invoke_model(self, execution: Execution, cancel: CancellationToken) -> ModelResponse:
        request = self._context.build(
            model=execution.model,
            messages=execution.messages,
            tools=[
                tool.spec()
                for name in sorted(execution.available_tools)
                if (tool := self._registry.get(name)) is not None
            ],
        )
        attempts = execution.limits.max_provider_retries + 1
        provider = self._provider
        streaming = self._stream and isinstance(provider, StreamingModelProvider)
        for attempt in range(1, attempts + 1):
            self._emit(
                execution,
                EventType.MODEL_INVOKED,
                provider=self._provider.name,
                model=execution.model,
                iteration=execution.iterations,
                attempt=attempt,
                stream=streaming,
            )
            # The attempt number travels with the request so a routing
            # provider can turn "the runtime is retrying" into "use the
            # next route" without keeping a retry budget of its own.
            attempt_request = request.model_copy(update={"attempt": attempt})
            try:
                if self._stream and isinstance(provider, StreamingModelProvider):
                    response = await self._consume_stream(
                        execution, provider, attempt_request, cancel
                    )
                else:
                    response = await provider.complete(attempt_request)
            except _Terminate:
                raise  # cancelled between two stream events
            except ProviderError as exc:
                if exc.retryable and attempt < attempts:
                    self._emit(execution, EventType.MODEL_RETRY, error=exc.message, attempt=attempt)
                    continue
                raise _Terminate(_S.FAILED, exc.code, exc.message) from exc
            except InvalidModelResponse as exc:
                # The call succeeded but the adapter could not map the answer.
                # Asking again would spend the retry budget on the same garbage,
                # so this fails the run under its own code (ADR-0011).
                raise _Terminate(_S.FAILED, exc.code, exc.message) from exc
            except Exception as exc:
                # An adapter bug or an SDK error it failed to map. Fail the run
                # instead of escaping run() and leaving the record non-terminal.
                raise _Terminate(
                    _S.FAILED,
                    ProviderError.code,
                    f"provider raised an unexpected {type(exc).__name__}",
                ) from exc
            if not isinstance(response, ModelResponse):
                raise _Terminate(
                    _S.FAILED, InvalidModelResponse.code, "provider returned a non-ModelResponse"
                )
            # Account for the response before judging it: the tokens were
            # spent even if the answer turns out to be unusable.
            entry = execution.ledger.record(
                provider=response.provider or self._provider.name,
                model=response.model,
                usage=response.usage,
            )
            execution.cost = self._prices.cost_of(execution.ledger.by_model())
            self._emit(
                execution,
                EventType.MODEL_RESPONDED,
                # The ledger's names, not the response's: those are untrusted
                # text and the ledger has made them safe to print.
                provider=entry.provider,
                model=entry.model,
                stop_reason=response.stop_reason.value,
                tool_calls=len(response.message.tool_calls),
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
            )
            if response.stop_reason is StopReason.TOOL_USE and not response.message.tool_calls:
                raise _Terminate(
                    _S.FAILED,
                    InvalidModelResponse.code,
                    "stop reason was tool_use but no tool calls were present",
                )
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    async def _consume_stream(
        self,
        execution: Execution,
        provider: StreamingModelProvider,
        request: ModelRequest,
        cancel: CancellationToken,
    ) -> ModelResponse:
        """Drain one streamed response into a ``ModelResponse`` (ADR-0013).

        Text is published as ``model.delta`` events while it arrives. Nothing
        else happens until the stream has ended properly: tool calls only
        exist once the accumulator has built the full response, and the caller
        then validates it exactly like a ``complete()`` result.
        """
        accumulator = StreamAccumulator(request.model)
        events = None
        try:
            events = provider.stream(request)
            async for event in events:
                accumulator.add(event)
                if isinstance(event, TextDelta) and event.text:
                    self._emit(
                        execution,
                        EventType.MODEL_DELTA,
                        text=event.text,
                        iteration=execution.iterations,
                    )
                # Each await on the stream is also where the wall-clock limit
                # can fire, so both limits apply between any two events.
                self._check_cancel(execution, cancel)
            return accumulator.result()
        except ProviderError as exc:
            self._record_interrupted(execution, accumulator)
            if exc.retryable and accumulator.has_output:
                # Part of an answer has already been published. A second
                # attempt would start a new, possibly different answer (with a
                # router, from a different model) behind text nobody can take
                # back, so a stream is only retried while it is still silent.
                raise ProviderError(
                    f"the response stream was interrupted after output had started: {exc.message}",
                    retryable=False,
                ) from exc
            raise
        except BaseException:
            # Cancellation, the wall-clock timeout, a malformed stream: the
            # tokens reported so far were still spent.
            self._record_interrupted(execution, accumulator)
            raise
        finally:
            # Closing the stream is what lets a provider release its
            # connection when the stream is abandoned half way.
            close = getattr(events, "aclose", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    await close()

    def _record_interrupted(self, execution: Execution, accumulator: StreamAccumulator) -> None:
        """Account for a stream that never became a response."""
        usage = accumulator.usage
        if usage.total_tokens == 0:
            return  # the provider had not reported anything yet
        execution.ledger.record(
            provider=accumulator.provider or self._provider.name,
            model=accumulator.model,
            usage=usage,
            complete=False,
        )
        execution.cost = self._prices.cost_of(execution.ledger.by_model())

    # ================================================================ tools
    async def _handle_tool_call(self, execution: Execution, call: ToolCall) -> ToolResult:
        self._emit(
            execution,
            EventType.TOOL_REQUESTED,
            tool_call_id=call.id,
            tool=call.name,
            arguments=call.arguments,
        )

        # Duplicate execution protection: a tool call ID runs at most once.
        if call.id in execution.seen_tool_call_ids:
            return self._reject(execution, call, "duplicate_tool_call", "tool call ID already used")
        execution.seen_tool_call_ids.add(call.id)

        if execution.tool_calls >= execution.limits.max_tool_calls:
            self._limit(execution, "max_tool_calls", str(execution.limits.max_tool_calls))
            raise _Terminate(
                _S.BUDGET_EXHAUSTED,
                "max_tool_calls",
                f"reached the maximum of {execution.limits.max_tool_calls} tool calls",
            )
        execution.tool_calls += 1

        # 1. Name and schema validation.
        validation = self._registry.validate(call.name, call.arguments, execution.available_tools)
        tool, arguments = validation.tool, validation.arguments
        if not validation.ok or tool is None or arguments is None:
            return self._reject(
                execution,
                call,
                validation.error_code or "invalid_tool_call",
                validation.error or "tool call could not be validated",
            )
        self._emit(execution, EventType.TOOL_VALIDATED, tool_call_id=call.id, tool=tool.name)

        # 2. Permission policy (default deny). A policy that crashes denies.
        try:
            decision = self._policy.evaluate(
                PolicyRequest(
                    tool=tool,
                    arguments=arguments,
                    user_id=execution.user_id,
                    workspace_id=execution.workspace_id,
                    agent_id=execution.agent_id,
                )
            )
        except Exception:
            decision = PolicyDecision(Decision.DENY, "policy evaluation failed")
        # A tool that declares requires_approval always gets a human, whatever
        # the policy said. The runtime enforces this, so a custom policy can't
        # forget it.
        if decision.decision is Decision.ALLOW and tool.requires_approval:
            decision = PolicyDecision(
                Decision.REQUIRE_APPROVAL, f"tool {tool.name!r} requires approval"
            )
        if decision.decision is Decision.DENY:
            self._emit(
                execution,
                EventType.POLICY_DENIED,
                tool_call_id=call.id,
                tool=tool.name,
                reason=decision.reason,
            )
            return _error_result(call, "permission_denied", decision.reason)

        # 3. Human approval, when required.
        if decision.decision is Decision.REQUIRE_APPROVAL:
            self._transition(execution, _S.AWAITING_APPROVAL)
            self._emit(
                execution,
                EventType.APPROVAL_REQUESTED,
                tool_call_id=call.id,
                tool=tool.name,
                reason=decision.reason,
            )
            try:
                answer = await self._approver.request(
                    ApprovalRequest(
                        execution_id=execution.id,
                        tool_call_id=call.id,
                        tool_name=tool.name,
                        arguments=arguments.model_dump(mode="json"),
                        reason=decision.reason,
                    )
                )
            except Exception:
                answer = False  # a broken approval channel declines
            approved = answer is True  # only an explicit True approves
            self._emit(
                execution, EventType.APPROVAL_RESOLVED, tool_call_id=call.id, approved=approved
            )
            self._transition(execution, _S.AWAITING_TOOL)
            if not approved:
                return _error_result(call, "approval_declined", "a human declined this tool call")
        else:
            self._emit(execution, EventType.POLICY_ALLOWED, tool_call_id=call.id, tool=tool.name)

        # 4. Execute.
        outcome = await self._registry.execute(
            tool,
            arguments,
            ToolContext(
                execution_id=execution.id,
                tool_call_id=call.id,
                user_id=execution.user_id,
                workspace_id=execution.workspace_id,
            ),
        )
        if outcome.ok:
            self._emit(
                execution,
                EventType.TOOL_COMPLETED,
                tool_call_id=call.id,
                tool=tool.name,
                content=outcome.content,
            )
        else:
            self._emit(
                execution,
                EventType.TOOL_FAILED,
                tool_call_id=call.id,
                tool=tool.name,
                code=outcome.error_code,
                content=outcome.content,
            )
        return ToolResult(
            tool_call_id=call.id,
            tool_name=tool.name,
            content=outcome.content,
            is_error=not outcome.ok,
        )

    def _reject(self, execution: Execution, call: ToolCall, code: str, error: str) -> ToolResult:
        self._emit(
            execution,
            EventType.TOOL_REJECTED,
            tool_call_id=call.id,
            tool=call.name,
            code=code,
            error=error,
        )
        return _error_result(call, code, error)

    # ================================================================ limits & state
    def _check_tokens(self, execution: Execution) -> None:
        cap = execution.limits.max_total_tokens
        if cap is not None and execution.usage.total_tokens > cap:
            self._limit(execution, "max_total_tokens", f"{execution.usage.total_tokens} > {cap}")
            raise _Terminate(
                _S.BUDGET_EXHAUSTED, "max_total_tokens", f"token budget of {cap} exceeded"
            )

    def _check_cost(self, execution: Execution) -> None:
        cap = execution.limits.max_cost
        if cap is None:
            return
        cost = execution.cost
        if cost.total is None:
            # Fail closed: a spending limit that can't be evaluated must not
            # behave like "no limit".
            unknown = ", ".join(
                f"{entry.provider}/{entry.model} ({entry.unknown_reason})" for entry in cost.unknown
            )
            self._limit(execution, "max_cost", f"cost unknown: {unknown}")
            raise _Terminate(
                _S.BUDGET_EXHAUSTED,
                "cost_unknown",
                f"max_cost is set but the cost of this run can't be computed: {unknown}",
            )
        if cost.total > cap:
            spent, allowed = format_money(cost.total), format_money(cap)
            self._limit(execution, "max_cost", f"{spent} > {allowed} {cost.currency}")
            raise _Terminate(
                _S.BUDGET_EXHAUSTED,
                "max_cost",
                f"cost budget of {allowed} {cost.currency} exceeded",
            )

    def _check_cancel(self, execution: Execution, cancel: CancellationToken) -> None:
        if cancel.cancelled:
            raise _Terminate(_S.CANCELLED, "cancelled", cancel.reason or "cancelled")

    def _limit(self, execution: Execution, limit: str, detail: str) -> None:
        self._emit(execution, EventType.LIMIT_REACHED, limit=limit, detail=detail)

    def _transition(self, execution: Execution, target: ExecutionState) -> None:
        previous = execution.transition(target)
        self._emit(
            execution, EventType.STATE_CHANGED, **{"from": previous.value, "to": target.value}
        )

    def _finish(
        self,
        execution: Execution,
        state: ExecutionState,
        code: str | None = None,
        message: str | None = None,
    ) -> None:
        if execution.state.is_terminal:  # already finished, e.g. completed then cancelled
            return
        execution.error_code, execution.error_message = code, message
        self._transition(execution, state)
        usage = execution.usage_summary()
        # One event carries the whole account (per-model usage and cost), so a
        # consumer never has to add up model.responded events to get it.
        self._emit(execution, EventType.USAGE_REPORTED, **usage, cost=execution.cost_summary())
        summary = {
            "iterations": execution.iterations,
            "tool_calls": execution.tool_calls,
            "model_calls": usage["model_calls"],
            "input_tokens": usage["input_tokens"],
            "output_tokens": usage["output_tokens"],
        }
        if state is _S.COMPLETED:
            self._emit(execution, EventType.EXECUTION_COMPLETED, result=execution.result, **summary)
        else:
            self._emit(
                execution,
                EventType.EXECUTION_FAILED,
                state=state.value,
                code=code,
                message=message,
                **summary,
            )

    def _emit(self, execution: Execution, type_: EventType, **data: object) -> None:
        seq = self._sequence.get(execution.id, 0)
        self._sequence[execution.id] = seq + 1
        self.events.publish(Event(type=type_, execution_id=execution.id, sequence=seq, data=data))


def _error_result(call: ToolCall, code: str, message: str) -> ToolResult:
    return ToolResult(
        tool_call_id=call.id,
        tool_name=call.name,
        content=json.dumps({"error": {"code": code, "message": message}}),
        is_error=True,
    )
