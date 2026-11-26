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
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.agents import (
    FINAL_STATUSES,
    MAX_CHAIN_TASKS,
    AgentRecord,
    TaskRecord,
)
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
    WAIT_VERSION,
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
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope

_SQL_DELEGATION_COLUMNS = (
    "task_id, agent_id, parent_task_id, parent_agent_id, parent_run, root_task_id, depth, "
    "payer_agent_id, authority, created_at, wait_until"
)
# The same row from a version 11 database, for a store that only looks:
# migration 12 added ``wait_until``, and a row from before it has no
# deadline, which is what NULL says (ADR-0021, section 15.7).
_DELEGATION_COLUMNS_OF_11 = (
    "task_id, agent_id, parent_task_id, parent_agent_id, parent_run, root_task_id, depth, "
    "payer_agent_id, authority, created_at, NULL AS wait_until"
)
_DELEGATION_WHERE = "WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
_SQL_GET_DELEGATION = f"SELECT {_SQL_DELEGATION_COLUMNS} FROM agent_delegations {_DELEGATION_WHERE}"  # noqa: S608 - constants only
_SQL_GET_DELEGATION_OF_11 = (
    f"SELECT {_DELEGATION_COLUMNS_OF_11} FROM agent_delegations {_DELEGATION_WHERE}"  # noqa: S608 - constants only
)
_SQL_INSERT_DELEGATION = (
    "INSERT INTO agent_delegations (user_id, workspace_id, task_id, agent_id, parent_task_id, "
    "parent_agent_id, parent_run, root_task_id, depth, payer_agent_id, authority, created_at, "
    "wait_until) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_COUNT_BY_RUN = (
    "SELECT COUNT(*) FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ? AND parent_run = ?"
)
_SQL_COUNT_BY_PARENT = (
    "SELECT COUNT(*) FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ?"
)
# The tasks of one chain: the follow-ups a trigger queued and the tasks
# that were delegated, counted together (the chain's first task is not in
# it: its ``chain_root`` is empty).
_SQL_COUNT_CHAIN = (
    "SELECT COUNT(*) FROM agent_tasks WHERE user_id = ? AND workspace_id = ? AND chain_root = ?"
)
# Which tree a task is in, without reading the rest of its row: a view
# still finds the tree when the row itself can't be used.
_SQL_ROOT_OF = (
    "SELECT root_task_id FROM agent_delegations "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
)
_SQL_COUNT_BY_ROOT = (
    "SELECT COUNT(*) FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND root_task_id = ?"
)
# In the order they were delegated. ``rowid`` and not ``created_at``: two
# rows can share a timestamp on a coarse clock.
_CHILDREN_WHERE = (
    "WHERE user_id = ? AND workspace_id = ? AND parent_task_id = ? ORDER BY rowid LIMIT ?"
)
_TREE_WHERE = "WHERE user_id = ? AND workspace_id = ? AND root_task_id = ? ORDER BY rowid LIMIT ?"
_SQL_CHILDREN = f"SELECT {_SQL_DELEGATION_COLUMNS} FROM agent_delegations {_CHILDREN_WHERE}"  # noqa: S608 - constants only
_SQL_CHILDREN_OF_11 = f"SELECT {_DELEGATION_COLUMNS_OF_11} FROM agent_delegations {_CHILDREN_WHERE}"  # noqa: S608 - constants only
_SQL_TREE = f"SELECT {_SQL_DELEGATION_COLUMNS} FROM agent_delegations {_TREE_WHERE}"  # noqa: S608 - constants only
_SQL_TREE_OF_11 = f"SELECT {_DELEGATION_COLUMNS_OF_11} FROM agent_delegations {_TREE_WHERE}"  # noqa: S608 - constants only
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
            above = _get_delegation(connection, scope, parent.id, wait=True)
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
                            # The name a model wrote: recorded so that a
                            # person can see what was tried. One that does
                            # not look like a name is recorded as its hash,
                            # like a tool name is (ADR-0018): the log holds
                            # no free text a model chose.
                            "target": _recorded_name(agent_id),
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
            # Until when the asking task waits for this child: from the
            # asking agent's stored configuration, at this moment, and kept
            # on the row. No caller hands it in, and nothing changes it.
            patience = asking.config.wait_at_most_seconds
            wait_until = None if patience is None else now + timedelta(seconds=patience)
            task_id = insert_task(
                connection,
                scope,
                target,
                objective,
                now=now,
                actor=DELEGATION_ACTOR,
                delegated_by=parent,
                delegation={
                    "delegated_by_task": parent.id,
                    "delegated_by_agent": asking.id,
                    "delegated_by_run": parent.runs,
                    "delegation_depth": depth,
                    "root_task": root,
                    "payer": payer,
                    "authority_sha256": authority_hash(document),
                    "objective_digest": objective_digest[:128],
                    **({} if wait_until is None else {"wait_until": _stamp(wait_until)}),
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
                    None if wait_until is None else _stamp(wait_until),
                ),
            )
            return Delegated(
                accepted=True,
                task_id=task_id,
                agent_id=target.id,
                depth=depth,
                message=(
                    f"queued as task {task_id} for agent {target.id}. Its answer is not "
                    "available in this run. If there is another piece of work that does "
                    "not depend on this one, delegate it now. Otherwise end this run with "
                    "a short note: this task is run again when what it delegated is over"
                    + (
                        ""
                        if wait_until is None
                        else " (or has been waited for as long as this agent waits)"
                    )
                    + ", and that run is shown the answers"
                ),
            )

    # ================================================================ reading
    def delegation_of(self, scope: Scope, task_id: str) -> DelegationRecord | None:
        """The delegation ``task_id`` came from, or None for a task nobody
        delegated."""
        with self._database.transaction(write=False) as connection:
            version = readable_version(self._database, connection)
            if version < DELEGATION_VERSION:
                return None
            return _get_delegation(connection, scope, task_id, wait=version >= WAIT_VERSION)

    def lineage(self, scope: Scope, task_id: str) -> tuple[DelegationRecord, ...]:
        """The delegations above ``task_id``, its own first and then its
        parent's, up to the tree's first task. Empty for a task nobody
        delegated. Raises :class:`StorageError` for a row that can't be
        read: whoever asks this is about to run the task."""
        with self._database.transaction(write=False) as connection:
            version = readable_version(self._database, connection)
            if version < DELEGATION_VERSION:
                return ()
            wait = version >= WAIT_VERSION
            rows: list[DelegationRecord] = []
            step = _get_delegation(connection, scope, task_id, wait=wait)
            # One more than a tree can be deep: a stored row that points
            # back up is not followed forever.
            for _ in range(MAX_DELEGATION_DEPTH + 1):
                if step is None:
                    break
                rows.append(step)
                step = _get_delegation(connection, scope, step.parent_task_id, wait=wait)
            return tuple(rows)

    def results_for(self, scope: Scope, task_id: str) -> tuple[DelegatedResult, ...]:
        """What ``task_id``'s children have to show, in the order they were
        delegated: every child, over or not. Texts as they are stored: the
        caller cleans and cuts them before a model is shown any.

        A child whose delegation row can't be read is in it as
        ``unreadable``, with nothing of its task: one bad row must not keep
        its parent from running, and must not be passed on as if it were
        sound."""
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            version = readable_version(self._database, connection)
            if version < DELEGATION_VERSION:
                return ()
            found = (
                connection.execute(_SQL_CHILDREN, (*key, task_id, _READ_LIMIT))
                if version >= WAIT_VERSION
                else connection.execute(_SQL_CHILDREN_OF_11, (*key, task_id, _READ_LIMIT))
            )
            results: list[DelegatedResult] = []
            for row in found.fetchall():
                try:
                    child = _delegation(row)
                except StorageError:
                    results.append(
                        DelegatedResult(
                            task_id=_shown_id(row[0]),
                            agent_id=_shown_id(row[1]),
                            parent_run=_shown_count(row[4]),
                            status="unreadable",
                        )
                    )
                    continue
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
        a tree of one. A delegation row that can't be read is shown as
        ``unreadable``, with what of it can be shown: this is a view, and
        the row a person is looking for is likely that one."""
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            version = readable_version(self._database, connection)
            if version < DELEGATION_VERSION:
                rows: list[tuple[DelegationRecord, bool]] = []
                root = task_id
            else:
                own = connection.execute(_SQL_ROOT_OF, (*key, task_id)).fetchone()
                root = task_id if own is None else _shown_id(own[0])
                stored = (
                    connection.execute(_SQL_TREE, (*key, root, _READ_LIMIT))
                    if version >= WAIT_VERSION
                    else connection.execute(_SQL_TREE_OF_11, (*key, root, _READ_LIMIT))
                )
                rows = [_delegation_for_view(row) for row in stored.fetchall()]
            first = _node(connection, scope, root, None)
            if first is None and not rows:
                return ()
            nodes = [first or TreeNode(task_id=root, agent_id="", status="removed")]
            for row, readable in rows:
                found = _node(connection, scope, row.task_id, row)
                node = found or TreeNode(
                    task_id=row.task_id,
                    agent_id=row.agent_id,
                    status="removed",
                    parent_task_id=row.parent_task_id,
                    parent_run=row.parent_run,
                    depth=row.depth,
                    wait_until=row.wait_until,
                )
                nodes.append(node if readable else node.model_copy(update={"unreadable": True}))
            now = self._clock()
        # A task waits while a child of it is not over and is still waited
        # for: the same question the queue asks (``_SQL_NEXT_DUE``).
        open_parents = {
            node.parent_task_id
            for node in nodes
            if node.status in {"queued", "running"}
            and (node.wait_until is None or node.wait_until > now)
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
        # Defence in depth: a claim is only given for an enabled agent, and
        # a run under a ceiling without the tool is not shown the tool. A
        # delegation is refused here all the same if either was got around.
        or asking.status != "enabled"
        or named not in asking.config.delegates
        or DELEGATE_TOOL not in asking.config.tools
        or (above is not None and DELEGATE_TOOL not in _ceiling_of(above).tools)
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
        step = _get_delegation(connection, scope, step.parent_task_id, wait=True)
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
    chain = parent.chain_root or parent.id
    in_chain = int(connection.execute(_SQL_COUNT_CHAIN, (*key, chain)).fetchone()[0])
    if in_chain >= MAX_CHAIN_TASKS:
        # One count for what triggers queue and what runs delegate
        # (ADR-0021, section 14): a trigger that answers a delegated task
        # with a task that delegates again would otherwise begin a new tree
        # each time round, and the tree's bound would never be reached.
        return (
            "chain_limit",
            f"the work this task is part of already led to {in_chain} more tasks, and that "
            "is as many as it may",
        )
    # An agent with a budget of its own was refused here in slice 1
    # (``target_budget``). Since slice 2 a delegated run is counted against
    # both: the budget of the agent the tree began with, and the budget of
    # the agent that runs it (ADR-0021, section 15.4). Both are checked by
    # the reservation of each run, under the ledger's write lock.
    return None


def _ceiling_of(above: DelegationRecord) -> Authority:
    """The ceiling a delegated task runs under. One that is not valid stops
    the delegation: its task should not be running at all."""
    try:
        return above.ceiling()
    except ValueError as exc:
        raise StorageError(str(exc)) from exc


def _ceiling(above: DelegationRecord | None) -> Authority | None:
    """The same, or None for a task nobody delegated."""
    return None if above is None else _ceiling_of(above)


def _recorded_name(name: str) -> str:
    """An agent's name as an audit record holds it: itself when it looks
    like one, and its hash otherwise."""
    if re.fullmatch(IDENTIFIER_PATTERN, name) is not None:
        return name
    return "sha256:" + hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:32]


# ---------------------------------------------------------------- reading rows
def _shown_id(value: object) -> str:
    """A stored ID of a row that may not be valid, safe to show."""
    text = value if isinstance(value, str) else ""
    return text if re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", text) is not None else "?"


def _shown_count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _delegation_for_view(row: tuple[object, ...]) -> tuple[DelegationRecord, bool]:
    """A stored delegation for a person to look at, and whether it is
    valid. One that is not is shown with what of it can be: never used to
    decide anything."""
    try:
        return _delegation(row), True
    except StorageError:
        return (
            DelegationRecord(
                task_id=_shown_id(row[0]),
                agent_id=_shown_id(row[1]),
                parent_task_id=_shown_id(row[2]),
                parent_agent_id=_shown_id(row[3]),
                parent_run=max(1, _shown_count(row[4])),
                root_task_id=_shown_id(row[5]),
                depth=min(max(1, _shown_count(row[6])), MAX_DELEGATION_DEPTH),
                payer_agent_id=_shown_id(row[7]),
                authority="",
                created_at=datetime.fromtimestamp(0, tz=UTC),
            ),
            False,
        )


def _get_delegation(
    connection: Connection, scope: Scope, task_id: str, *, wait: bool
) -> DelegationRecord | None:
    """``wait``: whether the database has the ``wait_until`` column (it has
    for every store that writes: only a look can be at a version before)."""
    key = (scope.user_id, scope.workspace_id, task_id)
    row = (
        connection.execute(_SQL_GET_DELEGATION, key).fetchone()
        if wait
        else connection.execute(_SQL_GET_DELEGATION_OF_11, key).fetchone()
    )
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
            wait_until=_optional_moment(row[10], what),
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
            wait_until=None if row is None else row.wait_until,
        )
    except ValidationError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc
