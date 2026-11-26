"""The ``delegate`` tool (ADR-0021, slices 1 and 2).

A run that is shown this tool can hand a bounded piece of work to another
agent, and up to ``MAX_DELEGATIONS_PER_RUN`` such pieces in one run, each
with a call of its own. The tool is built for **one claimed task**: it holds that task's ID
and the claim's lease token, and nothing a model sends can make it speak for
another task.

What a model chooses with it, and all it chooses:

* ``agent``: one name. The store accepts it only if the delegating agent's
  stored ``delegates`` list has it.
* ``task``: the objective, as text.

What it does not choose: the child's tools, approvals, limits, budget,
attempts, or anything about the task it runs in. Those come from stored
rows, in the store's transaction.

**The tool waits for nothing.** It queues the child and returns at once,
with the child's ID and the plain statement that the answer is not available
in this run. A run can't be suspended (ADR-0020, section 12.6), and a tool
that blocked until another agent finished would hold the parent's lease, its
time limit and its budget reservation for work it is not doing. The task is
run again when the child is over: :mod:`vanthor.memory.delegation`.

**The objective is model output, and is cleaned before it is stored.** A
person's objective is stored as typed (ADR-0020, section 11.1). A delegated
one was written by a model that may have been shown a secret, and its text
goes on into another model's context and into the parent's next run. So the
workspace's redaction is applied here, before the store sees it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.errors import ToolExecutionError
from vanthor.memory.delegation import (
    DELEGATE_TOOL,
    MAX_DELEGATED_OBJECTIVE_CHARS,
    MAX_DELEGATIONS_PER_RUN,
    Delegations,
)
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope
from vanthor.tools.base import RiskLevel, Tool, ToolContext

# The error code a model is shown when a delegation queued nothing. The
# reason is in the message, in the harness's words.
REFUSED_CODE = "delegation_refused"
_MAX_ROLE_CHARS = 200


class DelegateArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A name, and nothing that is not one: what a model writes here goes
    # into a refusal's audit record and onto a terminal.
    agent: str = Field(
        pattern=IDENTIFIER_PATTERN,
        max_length=64,
        description="The name of the agent to hand the work to. One of the names listed.",
    )
    task: str = Field(
        min_length=1,
        max_length=MAX_DELEGATED_OBJECTIVE_CHARS,
        description=(
            "What that agent should do, written so that it can be understood on its own: "
            "the other agent sees nothing of this conversation."
        ),
    )


class DelegationRefused(ToolExecutionError):
    code = REFUSED_CODE


def _description(delegates: Mapping[str, str]) -> str:
    """What a model is told about the tool. The names and the roles are
    what the operator stored: configuration, like an agent's instructions."""
    lines = [
        "Hand one self-contained piece of work to another agent. The work is queued and "
        "done later: its answer is NOT returned by this call. Pieces of work that do not "
        f"depend on each other can each be handed over with a call of their own, at most "
        f"{MAX_DELEGATIONS_PER_RUN} in one run. After your last successful call, end your "
        "run with a short note. This task is then run again from the start, and that run "
        "is shown each agent's answer as data, or that it has not finished. You may "
        "delegate to:",
    ]
    for name, role in sorted(delegates.items()):
        flat = " ".join(role.split())[:_MAX_ROLE_CHARS]
        lines.append(f"- {name}: {flat}" if flat else f"- {name}")
    return "\n".join(lines)


def delegate_tool(
    port: Delegations,
    scope: Scope,
    *,
    task_id: str,
    lease_token: str,
    delegates: Mapping[str, str],
    clean: Callable[[str], str],
    digest: Callable[[str], str],
) -> Tool:
    """The ``delegate`` tool of one claimed task.

    ``delegates`` maps each agent the delegating agent may use to the
    description its operator gave it: shown to the model so that it can
    choose, and no part of the check (the store reads the list itself).
    ``clean`` removes the workspace's secrets from the objective, and
    ``digest`` is what the audit record holds of it instead of the text.
    """

    def handler(arguments: DelegateArguments, context: ToolContext) -> dict[str, object]:
        objective = clean(arguments.task)
        if len(objective) > MAX_DELEGATED_OBJECTIVE_CHARS:
            # The text was within the bound as written (the arguments were
            # validated) and is past it now: cleaning replaced something in
            # it by a longer marker. Said as what it is, before the store
            # answers with a sentence about a length the model kept to. It
            # is not cut instead: a request with its end missing is a
            # different request.
            raise DelegationRefused(
                "nothing was delegated: the task text is too long once the secrets in it "
                "are replaced by their markers. Write the task without them, or shorter"
            )
        answer = port.delegate(
            scope,
            task_id,
            lease_token,
            agent_id=arguments.agent,
            objective=objective,
            objective_digest=digest(objective),
        )
        if not answer.accepted:
            raise DelegationRefused(f"nothing was delegated: {answer.message}")
        return {
            "delegated": True,
            "task": answer.task_id,
            "agent": answer.agent_id,
            "note": answer.message,
        }

    return Tool(
        name=DELEGATE_TOOL,
        description=_description(delegates),
        args_model=DelegateArguments,
        handler=handler,
        # It writes to the queue, inside this workspace's database.
        risk=RiskLevel.LOCAL_WRITE,
    )
