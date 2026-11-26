"""The SQLite side of delegation (ADR-0021): migration 11 in
:mod:`vanthor.memory.sqlite`, in the file the agents and the queue are in.

What is specific to this store:

* **A delegation is decided under the write lock, from stored rows.**
  :meth:`SQLiteDelegationStore.delegate` begins with ``BEGIN IMMEDIATE``,
  then checks that the caller still holds the task it speaks for (its lease
  token, compared as every other write of a worker is), then reads the
  delegating agent *as it is stored now*, the agent named, and the counts
  the bounds are about. Nothing a caller says about itself is believed:
  not its agent, not its depth, not what it may do.
* **The child, the delegation's row and the audit record are one write.**
  The task is inserted by the queue's own function
  (:func:`~vanthor.memory.sqlite_agents.insert_task`), which appends the
  ``task.enqueued`` record. There is no way for one to exist without the
  others.
* **A refusal is an answer, and it is recorded.** A model that names an
  agent outside the list or reaches a bound gets a sentence back and leaves
  a ``delegation.refused`` record. Nothing else is written.
* **Reading is separate from deciding.** What a parent's next run is shown
  (:meth:`results_for`) and what a person looks at (:meth:`tree`) read the
  rows as they are. A database from before delegation has none.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.agents import FINAL_STATUSES, AgentRecord, TaskRecord
from vanthor.memory.audit import DELEGATION_REFUSED, AuditEntry
from vanthor.memory.delegated import DelegatedResult
from vanthor.memory.delegation import (
    DELEGATE_TOOL,
    DELEGATION_ACTOR,
    MAX_DELEGATED_OBJECTIVE_CHARS,
    MAX_DELEGATION_DEPTH,
    MAX_DELEGATIONS_PER_RUN,
    MAX_DELEGATIONS_PER_TASK,
    MAX_TREE_TASKS,
    Authority,
    Delegated,
    DelegationRecord,
    RefusalReason,
    TreeNode,
    authority_of,
)
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.sqlite_agents import (
    DELEGATION_VERSION,
    _get_agent,
    _get_task,
    _held,
    _moment,
    _now,
    _optional_moment,
    _stamp,
    insert_task,
    readable_version,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import Scope

_SQL_DELEGATION_COLUMNS = (
    "task_id, agent_id, parent_task_id, parent_agent_id, parent_run, root_task_id, depth, "
    "payer_agent_id, authority, created_at"
)
_SQL_GET_DELEGATION = (
    f"SELECT {_SQL_DELEGATION_COLUMNS} FROM agent_delegations "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
)
_SQL_INSERT_DELEGATION = (
    "INSERT INTO agent_delegations (user_id, workspace_id, task_id, agent_id, parent_task_id, "
    "parent_agent_id, parent_run, root_task_id, depth, payer_agent_id, authority, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_COUNT_BY_RUN = (
    "SELECT COUNT(*) FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ? AND parent_run = ?"
)
_SQL_COUNT_BY_PARENT = (
    "SELECT COUNT(*) FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ?"
)
_SQL_COUNT_BY_ROOT = (
    "SELECT COUNT(*) FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND root_task_id = ?"
)
# In the order they were delegated. ``rowid`` and not ``created_at``: two
# rows can share a timestamp on a coarse clock.
_SQL_CHILDREN = (
    f"SELECT {_SQL_DELEGATION_COLUMNS} FROM agent_delegations "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND parent_task_id = ? ORDER BY rowid LIMIT ?"
)
_SQL_TREE = (
    f"SELECT {_SQL_DELEGATION_COLUMNS} FROM agent_delegations "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND root_task_id = ? ORDER BY rowid LIMIT ?"
)
# What a tree's view and a parent's next run need of a task. Never the
# lease token.
_SQL_TASK_FACTS = (
    "SELECT agent_id, status, runs, objective, result, error_code, created_at, finished_at "
    "FROM agent_tasks WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# More than any tree can hold: a row past the bound is a row the bound did
# not make, and a reader does not follow it forever.
_READ_LIMIT = 4 * MAX_TREE_TASKS


def authority_hash(document: str) -> str:
    """SHA-256 of a stored ceiling: what the audit record of a delegation
    holds of it. The document is tool names and numbers, nothing secret."""
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


class SQLiteDelegationStore:
    """:class:`~vanthor.memory.delegation.Delegations` in the SQLite file
    the queue is in, and the reads a worker and a person need.

    ``read_only=True`` is the store of a command that only looks: it creates
    and migrates nothing, and :meth:`delegate` raises (ADR-0020, 11.7).
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
        read_only: bool = False,
    ) -> None:
        self._database = SQLiteDatabase(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            label="agent database",
            read_only=read_only,
        )
        self._clock = clock
        if not read_only:
            self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    # ================================================================ deciding
    def delegate(
        self,
        scope: Scope,
        parent_task_id: str,
        lease_token: str,
        *,
        agent_id: str,
        objective: str,
        objective_digest: str = "",
    ) -> Delegated:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            parent = _get_task(connection, scope, parent_task_id)
            if parent is None or _held(connection, scope, parent_task_id, lease_token) is None:
                # Not the run that holds the task (any more). It speaks for
                # nobody, so nothing is written, not even a record: there
                # is no task this could be recorded against with any truth.
                return Delegated(
                    accepted=False,
                    reason="claim_lost",
                    message="this run no longer holds its task, and can delegate nothing",
                )
            asking = _get_agent(connection, scope, parent.agent_id)
            above = _get_delegation(connection, scope, parent.id)
            target = _get_agent(connection, scope, agent_id)
            refusal = _why_not(
                connection, scope, parent, asking, above, target, agent_id, objective
            )
            if refusal is not None or asking is None or target is None:
                reason, message = refusal or ("not_allowed", "that agent can't be delegated to")
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=DELEGATION_REFUSED,
                        actor=DELEGATION_ACTOR,
                        data={
                            "task": parent.id,
                            "agent": parent.agent_id,
                            "run": parent.runs,
                            # The name a model wrote, cut: it is recorded so
                            # that a person can see what was tried.
                            "target": agent_id[:64],
                            "reason": reason,
                        },
                    ),
                    now,
                )
                return Delegated(accepted=False, reason=reason, message=message)
            # The ceiling: what the run that asks may itself do, which is
            # its agent's stored configuration under its own task's ceiling.
            # Worked out here, from the rows, so no caller can hand one in.
            ceiling = authority_of(asking.config, _ceiling(above))
            document = ceiling.model_dump_json()
            depth = 1 if above is None else above.depth + 1
            root = parent.id if above is None else above.root_task_id
            payer = asking.id if above is None else above.payer_agent_id
            task_id = insert_task(
                connection,
                scope,
                target,
                objective,
                now=now,
                actor=DELEGATION_ACTOR,
                delegation={
                    "delegated_by_task": parent.id,
                    "delegated_by_agent": asking.id,
                    "delegated_by_run": parent.runs,
                    "delegation_depth": depth,
                    "root_task": root,
                    "payer": payer,
                    "authority_sha256": authority_hash(document),
                    "objective_digest": objective_digest[:128],
                },
            )
            connection.execute(
                _SQL_INSERT_DELEGATION,
                (
                    *key,
                    task_id,
                    target.id,
                    parent.id,
                    asking.id,
                    parent.runs,
                    root,
                    depth,
                    payer,
                    document,
                    _stamp(now),
                ),
            )
            return Delegated(
                accepted=True,
                task_id=task_id,
                agent_id=target.id,
                depth=depth,
                message=(
                    f"queued as task {task_id} for agent {target.id}. Its answer is not "
                    "available in this run. End this run now with a short note: this task "
                    "is run again when the delegated task is over, and that run is shown "
                    "the answer"
                ),
            )

    # ================================================================ reading
    def delegation_of(self, scope: Scope, task_id: str) -> DelegationRecord | None:
        """The delegation ``task_id`` came from, or None for a task nobody
        delegated."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < DELEGATION_VERSION:
                return None
            return _get_delegation(connection, scope, task_id)

    def results_for(self, scope: Scope, task_id: str) -> tuple[DelegatedResult, ...]:
        """What ``task_id``'s children have to show, in the order they were
        delegated: every child, over or not. Texts as they are stored: the
        caller cleans and cuts them before a model is shown any."""
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < DELEGATION_VERSION:
                return ()
            results: list[DelegatedResult] = []
            for row in connection.execute(_SQL_CHILDREN, (*key, task_id, _READ_LIMIT)).fetchall():
                child = _delegation(row)
                facts = connection.execute(_SQL_TASK_FACTS, (*key, child.task_id)).fetchone()
                if facts is None:
                    results.append(
                        DelegatedResult(
                            task_id=child.task_id,
                            agent_id=child.agent_id,
                            parent_run=child.parent_run,
                            status="removed",
                        )
                    )
                    continue
                status = str(facts[1])
                results.append(
                    DelegatedResult(
                        task_id=child.task_id,
                        agent_id=child.agent_id,
                        parent_run=child.parent_run,
                        status=status,  # type: ignore[arg-type]  # validated by the model
                        objective=str(facts[3]),
                        result=(
                            str(facts[4])
                            if status == "completed" and facts[4] is not None
                            else None
                        ),
                        error_code=str(facts[5]) if status in FINAL_STATUSES else "",
                    )
                )
            return tuple(results)

    def tree(self, scope: Scope, task_id: str) -> tuple[TreeNode, ...]:
        """The delegation tree ``task_id`` is part of, its first task first,
        then every delegated task in the order it was queued. Empty when
        there is no such task. A task that was never part of a delegation is
        a tree of one."""
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < DELEGATION_VERSION:
                rows: list[DelegationRecord] = []
                root = task_id
            else:
                own = _get_delegation(connection, scope, task_id)
                root = task_id if own is None else own.root_task_id
                rows = [
                    _delegation(row)
                    for row in connection.execute(_SQL_TREE, (*key, root, _READ_LIMIT)).fetchall()
                ]
            first = _node(connection, scope, root, None)
            if first is None and not rows:
                return ()
            nodes = [first or TreeNode(task_id=root, agent_id="", status="removed")]
            for row in rows:
                found = _node(connection, scope, row.task_id, row)
                nodes.append(
                    found
                    or TreeNode(
                        task_id=row.task_id,
                        agent_id=row.agent_id,
                        status="removed",
                        parent_task_id=row.parent_task_id,
                        parent_run=row.parent_run,
                        depth=row.depth,
                    )
                )
        open_parents = {
            node.parent_task_id for node in nodes if node.status in {"queued", "running"}
        }
        return tuple(
            node.model_copy(update={"waiting": True})
            if node.status == "queued" and node.task_id in open_parents
            else node
            for node in nodes
        )


# ---------------------------------------------------------------- the rules
def _why_not(
    connection: Connection,
    scope: Scope,
    parent: TaskRecord,
    asking: AgentRecord | None,
    above: DelegationRecord | None,
    target: AgentRecord | None,
    named: str,
    objective: str,
) -> tuple[RefusalReason, str] | None:
    """Why this delegation must queue nothing, or None. Called with the
    write lock held. The sentences are the harness's own: a model is shown
    them, so they name no agent it did not name itself."""
    key = (scope.user_id, scope.workspace_id)
    if (
        asking is None
        or named not in asking.config.delegates
        or DELEGATE_TOOL not in asking.config.tools
        or target is None
    ):
        # One answer for "not in the list", "no such agent" and "the list
        # was changed since this run began": which of them it is says
        # something about the workspace that a model has no use for.
        return "not_allowed", "this agent is not allowed to delegate to that agent"
    if not objective.strip() or len(objective) > MAX_DELEGATED_OBJECTIVE_CHARS:
        return (
            "objective",
            f"a delegated task needs an objective of 1 to {MAX_DELEGATED_OBJECTIVE_CHARS} "
            "characters",
        )
    # The agents above this task in its tree, the asking one included. An
    # agent can't be handed work by a task it is (indirectly) working for:
    # that is how a loop of agents starts.
    ancestors = {asking.id}
    step = above
    for _ in range(MAX_DELEGATION_DEPTH + 1):
        if step is None:
            break
        ancestors.add(step.parent_agent_id)
        step = _get_delegation(connection, scope, step.parent_task_id)
    if target.id in ancestors:
        return "cycle", "an agent can't delegate to itself or to an agent it is working for"
    if target.status != "enabled":
        return "target_unavailable", "that agent is switched off"
    depth = 1 if above is None else above.depth + 1
    if depth > MAX_DELEGATION_DEPTH:
        return (
            "depth_limit",
            f"this task is already {depth - 1} delegation(s) deep, and nothing is delegated "
            f"deeper than {MAX_DELEGATION_DEPTH}",
        )
    by_run = int(
        connection.execute(_SQL_COUNT_BY_RUN, (*key, parent.id, parent.runs)).fetchone()[0]
    )
    if by_run >= MAX_DELEGATIONS_PER_RUN:
        return (
            "run_limit",
            f"this run already delegated {by_run} task(s), and that is as many as one run may",
        )
    by_task = int(connection.execute(_SQL_COUNT_BY_PARENT, (*key, parent.id)).fetchone()[0])
    if by_task >= MAX_DELEGATIONS_PER_TASK:
        return (
            "task_limit",
            f"this task already delegated {by_task} task(s) over its runs, and that is as "
            "many as one task may",
        )
    root = parent.id if above is None else above.root_task_id
    in_tree = int(connection.execute(_SQL_COUNT_BY_ROOT, (*key, root)).fetchone()[0]) + 1
    if in_tree >= MAX_TREE_TASKS:
        return (
            "tree_limit",
            f"the work this task is part of already has {in_tree} tasks, and that is as many "
            "as it may have",
        )
    if (target.config.budget_day, target.config.budget_month) != (None, None):
        # A delegated run is counted against the budget of the agent the
        # tree began with. This agent has a budget of its own, which that
        # run would not be held to. Refused, instead of quietly ignoring a
        # limit a person set (ADR-0021, decision 3).
        return (
            "target_budget",
            "that agent has a spending budget of its own, and delegated work can't be counted "
            "against two budgets yet",
        )
    return None


def _ceiling(above: DelegationRecord | None) -> Authority | None:
    """The ceiling the asking task itself runs under, or None for a task
    nobody delegated. One that is not valid stops the delegation: its task
    should not be running at all."""
    if above is None:
        return None
    try:
        return above.ceiling()
    except ValueError as exc:
        raise StorageError(str(exc)) from exc


# ---------------------------------------------------------------- reading rows
def _get_delegation(connection: Connection, scope: Scope, task_id: str) -> DelegationRecord | None:
    row = connection.execute(
        _SQL_GET_DELEGATION, (scope.user_id, scope.workspace_id, task_id)
    ).fetchone()
    return None if row is None else _delegation(row)


def _delegation(row: tuple[object, ...]) -> DelegationRecord:
    what = f"the stored delegation of task {row[0]}"
    try:
        return DelegationRecord(
            task_id=str(row[0]),
            agent_id=str(row[1]),
            parent_task_id=str(row[2]),
            parent_agent_id=str(row[3]),
            parent_run=row[4],  # type: ignore[arg-type]  # validated by the model
            root_task_id=str(row[5]),
            depth=row[6],  # type: ignore[arg-type]
            payer_agent_id=str(row[7]),
            authority=str(row[8]),
            created_at=_moment(row[9], what),
        )
    except ValidationError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _node(
    connection: Connection, scope: Scope, task_id: str, row: DelegationRecord | None
) -> TreeNode | None:
    facts = connection.execute(
        _SQL_TASK_FACTS, (scope.user_id, scope.workspace_id, task_id)
    ).fetchone()
    if facts is None:
        return None
    what = f"the stored task {task_id}"
    try:
        return TreeNode(
            task_id=task_id,
            agent_id=str(facts[0]),
            status=facts[1],
            runs=facts[2],
            parent_task_id="" if row is None else row.parent_task_id,
            parent_run=0 if row is None else row.parent_run,
            depth=0 if row is None else row.depth,
            error_code=str(facts[5]),
            created_at=_moment(facts[6], what),
            finished_at=_optional_moment(facts[7], what),
        )
    except ValidationError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc
