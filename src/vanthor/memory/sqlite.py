"""The SQLite session store (ADR-0016), and the database both stores share.

Everything SQLite-specific about sessions is in this module, together with
what every table in the file needs: the schema's history, the migration
runner and the connection handling (:class:`SQLiteDatabase`). The knowledge
store (``memory/sqlite_knowledge.py``, ADR-0017) builds on that class. This
is the only module that imports ``sqlite3``.

How it behaves, and why:

* **One connection per operation.** Each method opens a connection, runs one
  transaction and closes the connection again. Nothing keeps the file open
  between calls, which matters on Windows (an open file can't be deleted or
  replaced) and means there is nothing to remember to close.
* **Explicit transactions.** The connection is in autocommit mode and every
  write begins with ``BEGIN IMMEDIATE``, which takes the write lock before
  anything is read. Two processes can therefore never both decide that the
  next message is number 5.
* **Parameters only.** Every statement is a module constant and every value
  is bound with ``?``. ``tests/security/`` checks both.
* **Every statement names the scope.** ``user_id`` and ``workspace_id`` are
  part of both primary keys and of every ``WHERE`` clause.
"""

from __future__ import annotations

import contextlib
import sqlite3
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePath, PureWindowsPath
from re import fullmatch

from pydantic import ValidationError

from vanthor.core.errors import SessionConflict, StorageError
from vanthor.core.messages import Message, Role
from vanthor.memory.redaction import clean_message
from vanthor.memory.store import (
    IDENTIFIER_PATTERN,
    NO_REVISION,
    LoadedSession,
    Scope,
    SessionRecord,
    StoredMessage,
    title_from,
)

# How long a writer waits for another process to finish before giving up.
DEFAULT_BUSY_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class Migration:
    """One step of the schema's history.

    The last statement of every migration sets ``PRAGMA user_version`` to the
    migration's own version, inside the same transaction as the rest, so a
    migration is applied completely or not at all. A migration that has
    shipped is never edited: a fix is a new migration.
    """

    version: int
    name: str
    statements: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="sessions and messages",
        statements=(
            """
            CREATE TABLE sessions (
                user_id       TEXT    NOT NULL,
                workspace_id  TEXT    NOT NULL,
                id            TEXT    NOT NULL,
                title         TEXT    NOT NULL,
                created_at    TEXT    NOT NULL,
                updated_at    TEXT    NOT NULL,
                touch_seq     INTEGER NOT NULL,
                message_count INTEGER NOT NULL CHECK (message_count >= 0),
                PRIMARY KEY (user_id, workspace_id, id)
            )
            """,
            """
            CREATE TABLE messages (
                user_id      TEXT    NOT NULL,
                workspace_id TEXT    NOT NULL,
                session_id   TEXT    NOT NULL,
                position     INTEGER NOT NULL CHECK (position >= 0),
                execution_id TEXT    NOT NULL,
                created_at   TEXT    NOT NULL,
                role         TEXT    NOT NULL CHECK (role IN ('user', 'assistant', 'tool')),
                content      TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, session_id, position),
                FOREIGN KEY (user_id, workspace_id, session_id)
                    REFERENCES sessions (user_id, workspace_id, id) ON DELETE CASCADE
            )
            """,
            "PRAGMA user_version = 1",
        ),
    ),
    Migration(
        # Project knowledge (ADR-0017). Plain tables only: the full-text index
        # over ``chunks`` is derived data and is built by the knowledge store
        # (``memory/sqlite_knowledge.py``), so a Python whose SQLite lacks
        # FTS5 can still open the database and use its sessions.
        version=2,
        name="knowledge documents, chunks and vectors",
        statements=(
            """
            CREATE TABLE documents (
                user_id       TEXT    NOT NULL,
                workspace_id  TEXT    NOT NULL,
                id            TEXT    NOT NULL,
                source        TEXT    NOT NULL,
                title         TEXT    NOT NULL,
                content_hash  TEXT    NOT NULL,
                char_count    INTEGER NOT NULL CHECK (char_count >= 0),
                chunk_count   INTEGER NOT NULL CHECK (chunk_count >= 0),
                created_at    TEXT    NOT NULL,
                updated_at    TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id),
                UNIQUE (user_id, workspace_id, source)
            )
            """,
            """
            CREATE TABLE chunks (
                user_id      TEXT    NOT NULL,
                workspace_id TEXT    NOT NULL,
                document_id  TEXT    NOT NULL,
                position     INTEGER NOT NULL CHECK (position >= 0),
                text         TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, document_id, position),
                FOREIGN KEY (user_id, workspace_id, document_id)
                    REFERENCES documents (user_id, workspace_id, id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE chunk_vectors (
                user_id      TEXT    NOT NULL,
                workspace_id TEXT    NOT NULL,
                document_id  TEXT    NOT NULL,
                position     INTEGER NOT NULL,
                model        TEXT    NOT NULL,
                dimensions   INTEGER NOT NULL CHECK (dimensions > 0),
                vector       BLOB    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, document_id, position),
                FOREIGN KEY (user_id, workspace_id, document_id, position)
                    REFERENCES chunks (user_id, workspace_id, document_id, position)
                    ON DELETE CASCADE
            )
            """,
            "PRAGMA user_version = 2",
        ),
    ),
    Migration(
        # Conflict detection by revision instead of by message count alone
        # (ADR-0016, review fixes). Existing sessions get the empty revision,
        # which is replaced the first time their messages change.
        version=3,
        name="session revisions",
        statements=(
            "ALTER TABLE sessions ADD COLUMN revision TEXT NOT NULL DEFAULT ''",
            "PRAGMA user_version = 3",
        ),
    ),
    Migration(
        # Workspace policies and the audit log (ADR-0018). The triggers make
        # the log append-only for anything that goes through SQL without
        # first dropping them: an UPDATE or DELETE on it is an error.
        version=4,
        name="workspace policies and the audit log",
        statements=(
            """
            CREATE TABLE workspace_policies (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                document     TEXT NOT NULL,
                revision     TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id)
            )
            """,
            """
            CREATE TABLE audit_log (
                user_id       TEXT    NOT NULL,
                workspace_id  TEXT    NOT NULL,
                sequence      INTEGER NOT NULL CHECK (sequence >= 1),
                created_at    TEXT    NOT NULL,
                type          TEXT    NOT NULL,
                actor         TEXT    NOT NULL,
                execution_id  TEXT    NOT NULL,
                data          TEXT    NOT NULL,
                previous_hash TEXT    NOT NULL,
                hash          TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, sequence)
            )
            """,
            """
            CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
            BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END
            """,
            """
            CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
            BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END
            """,
            "PRAGMA user_version = 4",
        ),
    ),
    Migration(
        # Append-only, third trigger (ADR-0018, review fixes). ``INSERT OR
        # REPLACE`` resolves a primary-key conflict by removing the old row,
        # and SQLite does not run DELETE triggers for that removal (unless
        # recursive triggers are on). So a record could be replaced in place
        # by an insert. A BEFORE INSERT trigger runs before the conflict is
        # resolved and sees the row that is about to be replaced.
        version=5,
        name="the audit log refuses an insert over an existing record",
        statements=(
            """
            CREATE TRIGGER audit_log_no_replace BEFORE INSERT ON audit_log
            WHEN EXISTS (
                SELECT 1 FROM audit_log
                WHERE user_id = NEW.user_id
                  AND workspace_id = NEW.workspace_id
                  AND sequence = NEW.sequence
            )
            BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END
            """,
            "PRAGMA user_version = 5",
        ),
    ),
    Migration(
        # Spending budgets and the usage ledger (ADR-0018, slice 2). Amounts
        # are TEXT: they are decimals, and SQLite's numbers are floats. The
        # ledger is ordinary data, not a log: a run's row is written when it
        # reserves and rewritten when it settles.
        version=6,
        name="workspace budgets and the usage ledger",
        statements=(
            """
            CREATE TABLE workspace_budgets (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                period       TEXT NOT NULL CHECK (period IN ('run', 'day', 'month')),
                amount       TEXT NOT NULL,
                currency     TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, period)
            )
            """,
            """
            CREATE TABLE usage_runs (
                user_id       TEXT    NOT NULL,
                workspace_id  TEXT    NOT NULL,
                execution_id  TEXT    NOT NULL,
                started_at    TEXT    NOT NULL,
                day           TEXT    NOT NULL,
                month         TEXT    NOT NULL,
                expires_at    TEXT    NOT NULL,
                status        TEXT    NOT NULL CHECK (status IN ('open', 'settled', 'released')),
                state         TEXT    NOT NULL,
                currency      TEXT    NOT NULL,
                reserved      TEXT,
                cost          TEXT,
                known_cost    TEXT    NOT NULL,
                charged       TEXT    NOT NULL,
                model_calls   INTEGER NOT NULL CHECK (model_calls >= 0),
                input_tokens  INTEGER NOT NULL CHECK (input_tokens >= 0),
                output_tokens INTEGER NOT NULL CHECK (output_tokens >= 0),
                finished_at   TEXT,
                PRIMARY KEY (user_id, workspace_id, execution_id)
            )
            """,
            """
            CREATE INDEX usage_runs_by_period
                ON usage_runs (user_id, workspace_id, month, day)
            """,
            """
            CREATE TABLE usage_models (
                user_id         TEXT    NOT NULL,
                workspace_id    TEXT    NOT NULL,
                execution_id    TEXT    NOT NULL,
                provider        TEXT    NOT NULL,
                model           TEXT    NOT NULL,
                calls           INTEGER NOT NULL CHECK (calls >= 0),
                input_tokens    INTEGER NOT NULL CHECK (input_tokens >= 0),
                output_tokens   INTEGER NOT NULL CHECK (output_tokens >= 0),
                unmetered_calls INTEGER NOT NULL CHECK (unmetered_calls >= 0),
                cost            TEXT,
                PRIMARY KEY (user_id, workspace_id, execution_id, provider, model),
                FOREIGN KEY (user_id, workspace_id, execution_id)
                    REFERENCES usage_runs (user_id, workspace_id, execution_id)
                    ON DELETE CASCADE
            )
            """,
            "PRAGMA user_version = 6",
        ),
    ),
    Migration(
        # Agents, their task queue and their run history (ADR-0020). An agent
        # row is never deleted: its ID is its identity, and every task and
        # run names it. ``lease_token`` is what makes a claim exclusive: it
        # is written with the claim and named by every later write.
        version=7,
        name="agents, the task queue and run history",
        statements=(
            """
            CREATE TABLE agents (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                id           TEXT NOT NULL,
                status       TEXT NOT NULL CHECK (status IN ('enabled', 'disabled')),
                config       TEXT NOT NULL,
                revision     TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id)
            )
            """,
            """
            CREATE TABLE agent_tasks (
                user_id          TEXT    NOT NULL,
                workspace_id     TEXT    NOT NULL,
                id               TEXT    NOT NULL,
                agent_id         TEXT    NOT NULL,
                objective        TEXT    NOT NULL,
                status           TEXT    NOT NULL CHECK (
                    status IN ('queued', 'running', 'completed', 'failed', 'cancelled')
                ),
                queue_seq        INTEGER NOT NULL,
                attempts         INTEGER NOT NULL CHECK (attempts >= 0),
                max_attempts     INTEGER NOT NULL CHECK (max_attempts >= 1),
                runs             INTEGER NOT NULL CHECK (runs >= 0),
                hand_backs       INTEGER NOT NULL DEFAULT 0 CHECK (hand_backs >= 0),
                available_at     TEXT    NOT NULL,
                created_at       TEXT    NOT NULL,
                updated_at       TEXT    NOT NULL,
                started_at       TEXT,
                finished_at      TEXT,
                lease_token      TEXT    NOT NULL DEFAULT '',
                lease_owner      TEXT    NOT NULL DEFAULT '',
                lease_expires_at TEXT,
                lease_deadline   TEXT,
                execution_id     TEXT    NOT NULL DEFAULT '',
                result           TEXT,
                error_code       TEXT    NOT NULL DEFAULT '',
                error_message    TEXT    NOT NULL DEFAULT '',
                PRIMARY KEY (user_id, workspace_id, id),
                FOREIGN KEY (user_id, workspace_id, agent_id)
                    REFERENCES agents (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX agent_tasks_by_status
                ON agent_tasks (user_id, workspace_id, status, queue_seq)
            """,
            """
            CREATE TABLE agent_runs (
                user_id       TEXT    NOT NULL,
                workspace_id  TEXT    NOT NULL,
                task_id       TEXT    NOT NULL,
                run           INTEGER NOT NULL CHECK (run >= 1),
                agent_id      TEXT    NOT NULL,
                worker        TEXT    NOT NULL,
                started_at    TEXT    NOT NULL,
                finished_at   TEXT,
                outcome       TEXT    NOT NULL,
                counted       INTEGER NOT NULL CHECK (counted IN (0, 1)),
                execution_id  TEXT    NOT NULL DEFAULT '',
                error_code    TEXT    NOT NULL DEFAULT '',
                iterations    INTEGER NOT NULL DEFAULT 0 CHECK (iterations >= 0),
                tool_calls    INTEGER NOT NULL DEFAULT 0 CHECK (tool_calls >= 0),
                model_calls   INTEGER NOT NULL DEFAULT 0 CHECK (model_calls >= 0),
                input_tokens  INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
                output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
                currency      TEXT    NOT NULL DEFAULT '',
                cost          TEXT,
                PRIMARY KEY (user_id, workspace_id, task_id, run),
                FOREIGN KEY (user_id, workspace_id, task_id)
                    REFERENCES agent_tasks (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX agent_runs_by_agent
                ON agent_runs (user_id, workspace_id, agent_id, started_at)
            """,
            "PRAGMA user_version = 7",
        ),
    ),
    Migration(
        # Scheduling (ADR-0020, slice 2). A schedule is a row that says when
        # a task is owed next. A firing becomes a task under the write lock,
        # and the two unique indexes are what make "one task per firing" and
        # "one task per key" true even if that code were wrong: the database
        # refuses the second row. Both are partial, so the tasks that have
        # neither a schedule nor a key (all of slice 1's) are not in them.
        version=8,
        name="schedules, firings and task keys",
        statements=(
            """
            CREATE TABLE agent_schedules (
                user_id       TEXT    NOT NULL,
                workspace_id  TEXT    NOT NULL,
                id            TEXT    NOT NULL,
                agent_id      TEXT    NOT NULL,
                spec          TEXT    NOT NULL,
                objective     TEXT    NOT NULL,
                status        TEXT    NOT NULL CHECK (status IN ('enabled', 'disabled')),
                missed        TEXT    NOT NULL,
                max_attempts  INTEGER,
                next_fire_at  TEXT    NOT NULL,
                last_fired_at TEXT,
                last_task_id  TEXT    NOT NULL DEFAULT '',
                fired         INTEGER NOT NULL DEFAULT 0 CHECK (fired >= 0),
                passed_over   INTEGER NOT NULL DEFAULT 0 CHECK (passed_over >= 0),
                consecutive_failures INTEGER NOT NULL DEFAULT 0
                    CHECK (consecutive_failures >= 0),
                counted_task_id TEXT  NOT NULL DEFAULT '',
                disabled_reason TEXT  NOT NULL DEFAULT '',
                revision      TEXT    NOT NULL,
                created_at    TEXT    NOT NULL,
                updated_at    TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id),
                FOREIGN KEY (user_id, workspace_id, agent_id)
                    REFERENCES agents (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX agent_schedules_by_next
                ON agent_schedules (user_id, workspace_id, status, next_fire_at)
            """,
            "ALTER TABLE agent_tasks ADD COLUMN dedupe_key TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE agent_tasks ADD COLUMN schedule_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE agent_tasks ADD COLUMN scheduled_for TEXT",
            """
            CREATE UNIQUE INDEX agent_tasks_one_per_key
                ON agent_tasks (user_id, workspace_id, agent_id, dedupe_key)
                WHERE dedupe_key != ''
            """,
            """
            CREATE UNIQUE INDEX agent_tasks_one_per_firing
                ON agent_tasks (user_id, workspace_id, schedule_id, scheduled_for)
                WHERE schedule_id != ''
            """,
            "PRAGMA user_version = 8",
        ),
    ),
    Migration(
        # Events (ADR-0020, slice 3). Two things. ``agent_run_events`` is a
        # run's stored event log: what the run published, after secrets were
        # removed and long values were cut. It is a log to read, not the
        # audit record, and unlike that one its rows can be removed later
        # (retention is slice 4). ``agent_triggers`` is a rule a person
        # stored: "when a task of this agent ends like this, queue that task
        # for that agent". The four new task columns say which trigger and
        # which task a task came from and how far down its chain it is, and
        # the unique index makes "one task per trigger per source task" true
        # whatever the code does.
        version=9,
        name="run event logs and triggers",
        statements=(
            """
            CREATE TABLE agent_triggers (
                user_id         TEXT    NOT NULL,
                workspace_id    TEXT    NOT NULL,
                id              TEXT    NOT NULL,
                source_agent_id TEXT    NOT NULL,
                on_status       TEXT    NOT NULL CHECK (
                    on_status IN ('completed', 'failed', 'any')
                ),
                target_agent_id TEXT    NOT NULL,
                objective       TEXT    NOT NULL,
                status          TEXT    NOT NULL CHECK (status IN ('enabled', 'disabled')),
                max_attempts    INTEGER,
                fired           INTEGER NOT NULL DEFAULT 0 CHECK (fired >= 0),
                skipped         INTEGER NOT NULL DEFAULT 0 CHECK (skipped >= 0),
                last_fired_at   TEXT,
                last_task_id    TEXT    NOT NULL DEFAULT '',
                revision        TEXT    NOT NULL,
                created_at      TEXT    NOT NULL,
                updated_at      TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id),
                FOREIGN KEY (user_id, workspace_id, source_agent_id)
                    REFERENCES agents (user_id, workspace_id, id),
                FOREIGN KEY (user_id, workspace_id, target_agent_id)
                    REFERENCES agents (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX agent_triggers_by_source
                ON agent_triggers (user_id, workspace_id, source_agent_id, status)
            """,
            "ALTER TABLE agent_tasks ADD COLUMN trigger_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE agent_tasks ADD COLUMN source_task_id TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE agent_tasks ADD COLUMN chain_root TEXT NOT NULL DEFAULT ''",
            """
            ALTER TABLE agent_tasks ADD COLUMN chain_depth INTEGER NOT NULL DEFAULT 0
                CHECK (chain_depth >= 0)
            """,
            """
            CREATE UNIQUE INDEX agent_tasks_one_per_trigger
                ON agent_tasks (user_id, workspace_id, trigger_id, source_task_id)
                WHERE trigger_id != ''
            """,
            """
            CREATE INDEX agent_tasks_by_chain
                ON agent_tasks (user_id, workspace_id, chain_root)
                WHERE chain_root != ''
            """,
            """
            CREATE TABLE agent_run_events (
                user_id      TEXT    NOT NULL,
                workspace_id TEXT    NOT NULL,
                task_id      TEXT    NOT NULL,
                run          INTEGER NOT NULL CHECK (run >= 1),
                seq          INTEGER NOT NULL CHECK (seq >= 0),
                at           TEXT    NOT NULL,
                type         TEXT    NOT NULL,
                data         TEXT    NOT NULL,
                cut          INTEGER NOT NULL DEFAULT 0 CHECK (cut IN (0, 1)),
                PRIMARY KEY (user_id, workspace_id, task_id, run, seq),
                FOREIGN KEY (user_id, workspace_id, task_id, run)
                    REFERENCES agent_runs (user_id, workspace_id, task_id, run)
            )
            """,
            "PRAGMA user_version = 9",
        ),
    ),
    Migration(
        # Operating agents (ADR-0020, slice 4). Two things. A run's row in the
        # usage ledger says which agent it was a run of ('' for a run at the
        # terminal), so that an agent's own budget can be reserved against by
        # the function that reserves against the workspace's. And a task that
        # was pruned leaves its dedupe key behind: "one task per key, ever"
        # must still be true when the task that held the key is gone.
        # Nothing that existed changes its meaning, and no store that only
        # looks reads either addition (section 12.7).
        version=10,
        name="the agent of a ledger row, and the keys of pruned tasks",
        statements=(
            "ALTER TABLE usage_runs ADD COLUMN agent_id TEXT NOT NULL DEFAULT ''",
            """
            CREATE INDEX usage_runs_by_agent
                ON usage_runs (user_id, workspace_id, agent_id, month)
                WHERE agent_id != ''
            """,
            """
            CREATE TABLE agent_pruned_keys (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                agent_id     TEXT NOT NULL,
                dedupe_key   TEXT NOT NULL,
                task_id      TEXT NOT NULL,
                pruned_at    TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, agent_id, dedupe_key)
            )
            """,
            "PRAGMA user_version = 10",
        ),
    ),
    Migration(
        # Delegation (ADR-0021, slice 1). One row per task that another
        # task's run delegated: which run of which task asked for it, the
        # first task of its tree, how deep it is, whose budget its runs are
        # counted against, and the ceiling of what its runs may do. The task
        # itself is an ordinary row of agent_tasks, and no column of that
        # table changes: a task with no row here was queued by a person, a
        # schedule or a trigger, as before.
        # No foreign key to agent_tasks, on purpose: a prune removes a
        # finished task (ADR-0020, section 12.1) and this row stays, as the
        # audit log's records of the same delegation do. It holds no
        # objective and no answer.
        version=11,
        name="delegated tasks",
        statements=(
            """
            CREATE TABLE agent_delegations (
                user_id         TEXT    NOT NULL,
                workspace_id    TEXT    NOT NULL,
                task_id         TEXT    NOT NULL,
                agent_id        TEXT    NOT NULL,
                parent_task_id  TEXT    NOT NULL,
                parent_agent_id TEXT    NOT NULL,
                parent_run      INTEGER NOT NULL CHECK (parent_run >= 1),
                root_task_id    TEXT    NOT NULL,
                depth           INTEGER NOT NULL CHECK (depth >= 1),
                payer_agent_id  TEXT    NOT NULL,
                authority       TEXT    NOT NULL,
                created_at      TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, task_id),
                CHECK (task_id != parent_task_id)
            )
            """,
            """
            CREATE INDEX agent_delegations_by_parent
                ON agent_delegations (user_id, workspace_id, parent_task_id)
            """,
            """
            CREATE INDEX agent_delegations_by_root
                ON agent_delegations (user_id, workspace_id, root_task_id)
            """,
            "PRAGMA user_version = 11",
        ),
    ),
    Migration(
        # Parallel children and waiting (ADR-0021, slice 2, section 15). Two
        # columns, each with a default that means "as before":
        # * agent_delegations.wait_until: until when the delegating task
        #   waits for this child. NULL: until the child is over, which is
        #   what every row written before this migration means.
        # * usage_runs.also_agent_id: the second agent a run is counted
        #   against. For a delegated run ``agent_id`` is the agent that pays
        #   (the one its tree began with) and this is the agent that ran it,
        #   so that a budget of its own holds what it runs for others too.
        #   '': nobody else, which is true of every row written before.
        # Neither changes what an existing column means. A store that only
        # looks reads a version 11 database with the statements of before
        # these columns (sqlite_agents.READABLE_VERSIONS).
        version=12,
        name="a deadline for waiting, and a second agent on a ledger row",
        statements=(
            "ALTER TABLE agent_delegations ADD COLUMN wait_until TEXT",
            "ALTER TABLE usage_runs ADD COLUMN also_agent_id TEXT NOT NULL DEFAULT ''",
            """
            CREATE INDEX usage_runs_by_also_agent
                ON usage_runs (user_id, workspace_id, also_agent_id, month)
                WHERE also_agent_id != ''
            """,
            "PRAGMA user_version = 12",
        ),
    ),
    Migration(
        # Verification (ADR-0021, slice 3, section 17). A task the harness
        # queued to check a delegated answer is a row of agent_delegations
        # like the work it checks: it hangs under the same parent, in the
        # same tree, is waited for until the same deadline, and is counted
        # against the same payer. One column says which task it checks:
        # * agent_delegations.verifies: the task whose answer this task
        #   checks. '': it checks nothing and is delegated work, which is
        #   what every row written before this migration means.
        # * agent_delegations.verdict_token: for a check, a random token the
        #   harness chose when it queued the check, after the work was
        #   answered. The verifier is told it, and only a last line that
        #   carries it is read as a verdict: the work can't have written
        #   one. '' for every other row. Never shown in a view or a record.
        # And one table holds the verdict the harness read, written once in
        # the write that completes the checking task. It is a table of its
        # own because a delegation's row is never updated (section 15.2).
        # The reason is the checker's own words, already cleaned of secrets
        # when its answer was stored, and cut.
        # No existing column changes its meaning. A store that only looks
        # reads a version 12 database with the statements of before
        # (sqlite_agents.READABLE_VERSIONS).
        version=13,
        name="tasks that check a delegated answer, and their verdicts",
        statements=(
            "ALTER TABLE agent_delegations ADD COLUMN verifies TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE agent_delegations ADD COLUMN verdict_token TEXT NOT NULL DEFAULT ''",
            """
            CREATE INDEX agent_delegations_by_verified
                ON agent_delegations (user_id, workspace_id, verifies)
                WHERE verifies != ''
            """,
            """
            CREATE TABLE agent_verdicts (
                user_id         TEXT    NOT NULL,
                workspace_id    TEXT    NOT NULL,
                task_id         TEXT    NOT NULL,
                subject_task_id TEXT    NOT NULL,
                verdict         TEXT    NOT NULL
                                CHECK (verdict IN ('accepted', 'rejected', 'unsure')),
                parsed          INTEGER NOT NULL CHECK (parsed IN (0, 1)),
                reason          TEXT    NOT NULL DEFAULT '',
                decided_at      TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, task_id)
            )
            """,
            "PRAGMA user_version = 13",
        ),
    ),
    Migration(
        # Shared context (ADR-0021, slice 4, section 18). A delegated answer
        # that may become project knowledge is first a *proposal*: a row
        # here, which no retrieval reads. A person accepts or rejects each
        # one, and accepting is the write that stores the document.
        # * text: the answer as a document would hold it, cleaned of secrets
        #   when the answer was stored. Kept only while the proposal is
        #   pending: the write that decides it empties the column (an
        #   accepted text is in ``documents``, a rejected one is nowhere).
        # * content_hash: SHA-256 of that text. It stays, so that the same
        #   text is not put before a person twice.
        # * the task and agent that answered, the task and agent that
        #   asked, and the tree's first task: where the text came from.
        # No foreign key to a task: a prune removes tasks and must not fail
        # on, or cascade into, this table (as for agent_delegations).
        # Nothing existing changes. A store that only looks reads a version
        # 13 database with the statements of before and finds no proposal
        # (sqlite_agents.READABLE_VERSIONS).
        version=14,
        name="delegated answers proposed as project knowledge",
        statements=(
            """
            CREATE TABLE knowledge_proposals (
                user_id         TEXT    NOT NULL,
                workspace_id    TEXT    NOT NULL,
                id              TEXT    NOT NULL,
                task_id         TEXT    NOT NULL,
                agent_id        TEXT    NOT NULL,
                parent_task_id  TEXT    NOT NULL,
                parent_agent_id TEXT    NOT NULL,
                root_task_id    TEXT    NOT NULL,
                text            TEXT    NOT NULL,
                content_hash    TEXT    NOT NULL,
                char_count      INTEGER NOT NULL CHECK (char_count >= 0),
                status          TEXT    NOT NULL
                                CHECK (status IN ('pending', 'accepted', 'rejected')),
                created_at      TEXT    NOT NULL,
                decided_at      TEXT,
                decided_by      TEXT    NOT NULL DEFAULT '',
                document_id     TEXT    NOT NULL DEFAULT '',
                seq             INTEGER NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX knowledge_proposals_by_status
                ON knowledge_proposals (user_id, workspace_id, status, seq)
            """,
            """
            CREATE INDEX knowledge_proposals_by_hash
                ON knowledge_proposals (user_id, workspace_id, content_hash)
            """,
            "PRAGMA user_version = 14",
        ),
    ),
    Migration(
        # v0.7 slice 1 (ADR-0022): repositories a person registered and the
        # assignments on them.
        # * forge_repos: one row per name. ``path`` is the dedicated
        #   checkout, ``config`` what may be written there and which agents
        #   work on it. A row is never deleted (assignments name it):
        #   ``status`` says whether it is registered.
        # * forge_assignments: one row per assignment. ``requirement`` is a
        #   person's text and is written once, by the insert: no statement
        #   changes it. ``approval`` is written once, by the write that
        #   approves: the base commit and the registration as it was then.
        #   ``checkout`` is the path the assignment holds from then on.
        # * ``status`` has no CHECK in either table: the later slices add
        #   states, and SQLite can't change a CHECK without rebuilding the
        #   table. The store reads a status it does not know as a row that
        #   is not valid.
        # * forge_one_assignment_per_checkout: SQLite itself refuses a
        #   second assignment that holds the same directory, in whatever
        #   workspace. It is the one statement here that is not scoped, on
        #   purpose: two agents writing in one directory overwrite each
        #   other whoever they belong to.
        # Nothing existing changes. A store that only looks reads a version
        # 14 database with the statements of before and finds no repository
        # and no assignment (sqlite_agents.READABLE_VERSIONS).
        version=15,
        name="forge: registered repositories and assignments",
        statements=(
            """
            CREATE TABLE forge_repos (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                name         TEXT NOT NULL,
                status       TEXT NOT NULL,
                path         TEXT NOT NULL,
                config       TEXT NOT NULL,
                revision     TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, name)
            )
            """,
            """
            CREATE TABLE forge_assignments (
                user_id            TEXT    NOT NULL,
                workspace_id       TEXT    NOT NULL,
                id                 TEXT    NOT NULL,
                repo               TEXT    NOT NULL,
                title              TEXT    NOT NULL,
                requirement        TEXT    NOT NULL,
                requirement_sha256 TEXT    NOT NULL,
                status             TEXT    NOT NULL,
                config             TEXT    NOT NULL,
                approval           TEXT    NOT NULL DEFAULT '',
                checkout           TEXT    NOT NULL DEFAULT '',
                created_at         TEXT    NOT NULL,
                created_by         TEXT    NOT NULL DEFAULT '',
                approved_at        TEXT,
                approved_by        TEXT    NOT NULL DEFAULT '',
                cancelled_at       TEXT,
                cancelled_by       TEXT    NOT NULL DEFAULT '',
                seq                INTEGER NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX forge_assignments_by_status
                ON forge_assignments (user_id, workspace_id, status, seq)
            """,
            """
            CREATE UNIQUE INDEX forge_one_assignment_per_checkout
                ON forge_assignments (checkout)
                WHERE status NOT IN ('draft', 'cancelled')
            """,
            "PRAGMA user_version = 15",
        ),
    ),
    Migration(
        # v0.7 slice 2 (ADR-0022, section 16): the change set of an
        # assignment. One row per successful write of one file through the
        # write tool.
        # * ``seq`` counts the writes of one assignment, from 1.
        # * ``path`` is relative to the checkout. A model wrote it, and the
        #   store holds it to the fixed spelling before it is inserted.
        # * ``before_sha256`` is the SHA-256 of the file before the write,
        #   or the word ``absent``. ``after_sha256`` is the file after it.
        # * ``original`` is the file's text before the assignment's first
        #   write of it: what a diff starts from. NULL on every later row of
        #   the path and for a file that was not there.
        # A row is inserted and never changed: no statement updates or
        # deletes one. Nothing existing changes. A store that only looks
        # reads a version 15 database with the statements of before and
        # finds no change set (sqlite_agents.READABLE_VERSIONS).
        version=16,
        name="forge: the change set of an assignment",
        statements=(
            """
            CREATE TABLE forge_changes (
                user_id       TEXT    NOT NULL,
                workspace_id  TEXT    NOT NULL,
                assignment_id TEXT    NOT NULL,
                seq           INTEGER NOT NULL CHECK (seq >= 1),
                path          TEXT    NOT NULL,
                before_sha256 TEXT    NOT NULL,
                after_sha256  TEXT    NOT NULL,
                after_bytes   INTEGER NOT NULL CHECK (after_bytes >= 0),
                original      TEXT,
                task_id       TEXT    NOT NULL DEFAULT '',
                execution_id  TEXT    NOT NULL DEFAULT '',
                created_at    TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id, assignment_id, seq)
            )
            """,
            "PRAGMA user_version = 16",
        ),
    ),
    # v0.7 slice 3 (ADR-0022, section 17): the stages of an assignment. A
    # row per assignment and stage, inserted by the write that queues the
    # stage's task: which task it is, for ``planning`` the plan the harness
    # stored when that task completed, for ``working`` when the checkout
    # was found at the approved commit. One table, no change to an existing
    # one: a version 16 database is read as it is, and has no stage, which
    # is true of it. A task belongs to at most one stage (the unique index):
    # the worker asks by the task it claimed.
    Migration(
        version=17,
        name="forge: the stages of an assignment",
        statements=(
            """
            CREATE TABLE forge_stages (
                user_id       TEXT NOT NULL,
                workspace_id  TEXT NOT NULL,
                assignment_id TEXT NOT NULL,
                stage         TEXT NOT NULL,
                task_id       TEXT NOT NULL,
                plan          TEXT,
                plan_sha256   TEXT NOT NULL DEFAULT '',
                checked_at    TEXT,
                checked_run   INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, assignment_id, stage)
            )
            """,
            """
            CREATE UNIQUE INDEX forge_stages_by_task
                ON forge_stages (user_id, workspace_id, task_id)
            """,
            "PRAGMA user_version = 17",
        ),
    ),
    # v0.7 slice 4 (ADR-0022, section 18): the review of an assignment's
    # change set, and the assignment's cost limit.
    #
    # * ``forge_reviews``: one row per assignment, inserted by the write
    #   that completes the working stage. It holds who reviews, the task
    #   that was queued for it (``''``: none was), the token its verdict
    #   line must carry, what the reviewer was shown (counts and the
    #   patch's hash, written before each run), and how it ended, written
    #   once: a verdict, or none with one word for why.
    # * ``usage_runs.assignment_id``: the assignment a ledger row's run was
    #   a stage of, ``''`` for every other run and for every row written
    #   before. The limit is compared with the rows that carry the ID.
    #
    # Nothing existing changes its meaning: a version 17 database is read
    # as it is, has no review and no run of an assignment in its ledger,
    # which is true of it (no cost limit was enforced before).
    Migration(
        version=18,
        name="forge: the review of a change set, and the assignment's cost limit",
        statements=(
            """
            CREATE TABLE forge_reviews (
                user_id       TEXT NOT NULL,
                workspace_id  TEXT NOT NULL,
                assignment_id TEXT NOT NULL,
                reviewer      TEXT NOT NULL DEFAULT '',
                task_id       TEXT NOT NULL DEFAULT '',
                work_task_id  TEXT NOT NULL DEFAULT '',
                verdict_token TEXT NOT NULL DEFAULT '',
                shown_run     INTEGER NOT NULL DEFAULT 0,
                shown_files   INTEGER NOT NULL DEFAULT 0,
                total_files   INTEGER NOT NULL DEFAULT 0,
                shown_chars   INTEGER NOT NULL DEFAULT 0,
                shown_sha256  TEXT NOT NULL DEFAULT '',
                outcome       TEXT NOT NULL DEFAULT '',
                verdict       TEXT NOT NULL DEFAULT '',
                parsed        INTEGER NOT NULL DEFAULT 0,
                fully_shown   INTEGER NOT NULL DEFAULT 0,
                reason        TEXT NOT NULL DEFAULT '',
                why_none      TEXT NOT NULL DEFAULT '',
                detail        TEXT NOT NULL DEFAULT '',
                created_at    TEXT NOT NULL,
                settled_at    TEXT,
                PRIMARY KEY (user_id, workspace_id, assignment_id)
            )
            """,
            "ALTER TABLE usage_runs ADD COLUMN assignment_id TEXT NOT NULL DEFAULT ''",
            """
            CREATE INDEX usage_runs_by_assignment
                ON usage_runs (user_id, workspace_id, assignment_id)
                WHERE assignment_id != ''
            """,
            "PRAGMA user_version = 18",
        ),
    ),
    # v0.7 slice 5 (ADR-0022, section 20): the push. Founder decisions 2
    # and 3 (2026-12-01): a branch and a draft pull request on GitHub, for
    # the sandbox repository, with a token.
    #
    # * ``forge_remotes``: the GitHub repository a person linked to one
    #   registration (``repo_revision``), and the NAME of the environment
    #   variable its token is read from. **No column holds a token**, and
    #   none ever may: a value is read at the moment of a call and kept
    #   nowhere. One row per repository name, rewritten when a person links
    #   again and marked ``unlinked`` when they take the link away.
    # * ``forge_pushes``: one row per assignment, inserted by the write
    #   that records the intent before anything is sent. What the person
    #   was shown (the patch's hash, the verdict word), a digest of what is
    #   sent, and the outcome: the commit and the pull request's number.
    #
    # Nothing existing changes: a version 18 database is read as it is,
    # and has no link and no push, which is true of it
    # (sqlite_agents.READABLE_VERSIONS).
    Migration(
        version=19,
        name="forge: a linked GitHub repository, and the push of a change set",
        statements=(
            """
            CREATE TABLE forge_remotes (
                user_id       TEXT NOT NULL,
                workspace_id  TEXT NOT NULL,
                repo          TEXT NOT NULL,
                repo_revision TEXT NOT NULL,
                owner         TEXT NOT NULL,
                name          TEXT NOT NULL,
                token_env     TEXT NOT NULL,
                status        TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, repo)
            )
            """,
            """
            CREATE TABLE forge_pushes (
                user_id       TEXT NOT NULL,
                workspace_id  TEXT NOT NULL,
                assignment_id TEXT NOT NULL,
                status        TEXT NOT NULL,
                remote        TEXT NOT NULL,
                branch        TEXT NOT NULL,
                base_commit   TEXT NOT NULL,
                base_branch   TEXT NOT NULL,
                patch_sha256  TEXT NOT NULL,
                files         INTEGER NOT NULL,
                verdict_shown TEXT NOT NULL DEFAULT '',
                sent_sha256   TEXT NOT NULL,
                attempts      INTEGER NOT NULL DEFAULT 1,
                last_failure  TEXT NOT NULL DEFAULT '',
                commit_sha    TEXT NOT NULL DEFAULT '',
                pull_number   INTEGER NOT NULL DEFAULT 0,
                pull_draft    INTEGER NOT NULL DEFAULT 0,
                pull_opened   INTEGER NOT NULL DEFAULT 0,
                started_at    TEXT NOT NULL,
                finished_at   TEXT,
                PRIMARY KEY (user_id, workspace_id, assignment_id)
            )
            """,
            "PRAGMA user_version = 19",
        ),
    ),
    # v0.7 slice 6 (ADR-0022, section 21): what CI on GitHub came to for a
    # pushed commit, and the fix rounds of an assignment. Founder decision
    # 1 (2026-11-26): tests run on GitHub's CI only, and VANTHOR reads the
    # result.
    #
    # * ``forge_checks``: one row per assignment and round (0: the first
    #   push), written by ``forge sync``: the commit, one word for how its
    #   workflow runs had ended, counts, how the pull request and the
    #   branch were found, and ``failure``: what CI reported, **text from
    #   outside**, cleaned of secrets, plain ASCII, at most 8,000
    #   characters. A later sync of the same commit rewrites the row.
    # * ``forge_rounds``: one row per fix round a person started: the
    #   commit CI failed on (the parent of the round's commit), the
    #   coder's task, and the commit the round's push made, once it has.
    #
    # **Two tables, and no column of an existing one changes**: the stage,
    # the review and the push of a fix round are written into the rows the
    # first round made (``forge_stages``, ``forge_reviews``,
    # ``forge_pushes``), by statements that name what they replace. A
    # version 19 database is read as it is, and has no CI result and no
    # fix round, which is true of it (sqlite_agents.READABLE_VERSIONS).
    Migration(
        version=20,
        name="forge: CI results of a pushed commit, and fix rounds",
        statements=(
            """
            CREATE TABLE forge_checks (
                user_id        TEXT NOT NULL,
                workspace_id   TEXT NOT NULL,
                assignment_id  TEXT NOT NULL,
                round          INTEGER NOT NULL CHECK (round >= 0),
                commit_sha     TEXT NOT NULL,
                outcome        TEXT NOT NULL,
                runs           INTEGER NOT NULL DEFAULT 0,
                failed_runs    INTEGER NOT NULL DEFAULT 0,
                pending_runs   INTEGER NOT NULL DEFAULT 0,
                failed_jobs    INTEGER NOT NULL DEFAULT 0,
                pull_state     TEXT NOT NULL DEFAULT '',
                branch_state   TEXT NOT NULL DEFAULT '',
                failure        TEXT NOT NULL DEFAULT '',
                failure_sha256 TEXT NOT NULL DEFAULT '',
                log_word       TEXT NOT NULL DEFAULT '',
                reads          INTEGER NOT NULL DEFAULT 1,
                read_at        TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, assignment_id, round)
            )
            """,
            """
            CREATE TABLE forge_rounds (
                user_id        TEXT NOT NULL,
                workspace_id   TEXT NOT NULL,
                assignment_id  TEXT NOT NULL,
                round          INTEGER NOT NULL CHECK (round >= 1),
                parent_commit  TEXT NOT NULL,
                pull_number    INTEGER NOT NULL,
                failure_sha256 TEXT NOT NULL,
                task_id        TEXT NOT NULL,
                pushed_commit  TEXT NOT NULL DEFAULT '',
                created_at     TEXT NOT NULL,
                created_by     TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (user_id, workspace_id, assignment_id, round)
            )
            """,
            "PRAGMA user_version = 20",
        ),
    ),
    # v0.8 slice 3 (ADR-0024, section 13.4): which route of a named chain a
    # usage line's calls went to (``chat/fast``), and '' for a provider that
    # was called directly, which is every line written before.
    #
    # **One column, and nothing else changes.** The table's key stays
    # provider and model: a price belongs to those, and two routes of one
    # chain with the same provider and model are one line (labelled
    # ``chat/*``, decision 21 of ADR-0024). The label is read by
    # ``vanthor usage --by route`` and by nothing that decides: no budget,
    # no reservation and no limit. A version 20 database is read as it is
    # by a store that only looks: nothing such a store reads names the
    # column (sqlite_agents.READABLE_VERSIONS).
    Migration(
        version=21,
        name="usage: the route of a named chain on a ledger line",
        statements=(
            "ALTER TABLE usage_models ADD COLUMN route TEXT NOT NULL DEFAULT ''",
            "PRAGMA user_version = 21",
        ),
    ),
    # v0.8 slice 4 (ADR-0024, sections 14.9 and 19): what the assistant
    # remembers, whom it may hand work to, what it handed on, and the mark
    # that keeps a workspace's content on this machine (section 9.4).
    #
    # **Eight tables, and no existing table changes.** The ``assistant_*``
    # tables are read and written only by ``memory/sqlite_assistant.py``,
    # for ``vanthor chat`` and ``vanthor memory``: no worker, no
    # ``vanthor run`` and nothing of Forge names one. ``workspace_marks``
    # is ``memory/sqlite_marks.py``'s. A version 21 database is read as it
    # is by a store that only looks: nothing such a store reads is in these
    # tables, and a database without ``workspace_marks`` has no mark, which
    # is true of it (sqlite_agents.READABLE_VERSIONS).
    #
    # The search over facts and recalled pieces is computed in the process
    # (decision 82), so there is no full-text index here to keep in step:
    # a row that is deleted is gone from every search with that one
    # statement.
    Migration(
        version=22,
        name="assistant: facts, summaries, recall, hand-offs, and the local-only mark",
        statements=(
            """
            CREATE TABLE assistant_facts (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                id           TEXT NOT NULL,
                text         TEXT NOT NULL,
                pinned       INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
                origin       TEXT NOT NULL CHECK (origin IN ('person', 'model')),
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id)
            )
            """,
            """
            CREATE TABLE assistant_summaries (
                user_id        TEXT NOT NULL,
                workspace_id   TEXT NOT NULL,
                id             TEXT NOT NULL,
                session_id     TEXT NOT NULL,
                first_position INTEGER NOT NULL CHECK (first_position >= 0),
                last_position  INTEGER NOT NULL CHECK (last_position >= first_position),
                covers_from    TEXT NOT NULL,
                covers_to      TEXT NOT NULL,
                level          INTEGER NOT NULL DEFAULT 1 CHECK (level >= 1),
                text           TEXT NOT NULL,
                edited         INTEGER NOT NULL DEFAULT 0 CHECK (edited IN (0, 1)),
                created_at     TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX assistant_summaries_by_session
                ON assistant_summaries (user_id, workspace_id, session_id, first_position)
            """,
            """
            CREATE TABLE assistant_pieces (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                id           TEXT NOT NULL,
                session_id   TEXT NOT NULL,
                position     INTEGER NOT NULL CHECK (position >= 0),
                said_at      TEXT NOT NULL,
                text         TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX assistant_pieces_by_session
                ON assistant_pieces (user_id, workspace_id, session_id, position)
            """,
            """
            CREATE TABLE assistant_progress (
                user_id            TEXT NOT NULL,
                workspace_id       TEXT NOT NULL,
                session_id         TEXT NOT NULL,
                summarised_through INTEGER NOT NULL CHECK (summarised_through >= 0),
                PRIMARY KEY (user_id, workspace_id, session_id)
            )
            """,
            """
            CREATE TABLE assistant_vectors (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                kind         TEXT NOT NULL CHECK (kind IN ('fact', 'turn')),
                ref_id       TEXT NOT NULL,
                model        TEXT NOT NULL,
                dimensions   INTEGER NOT NULL CHECK (dimensions > 0),
                vector       BLOB NOT NULL,
                PRIMARY KEY (user_id, workspace_id, kind, ref_id, model)
            )
            """,
            """
            CREATE TABLE assistant_targets (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                name         TEXT NOT NULL,
                kind         TEXT NOT NULL CHECK (kind IN ('agent', 'external')),
                added_at     TEXT NOT NULL,
                added_by     TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, name)
            )
            """,
            """
            CREATE TABLE assistant_handoffs (
                user_id         TEXT NOT NULL,
                workspace_id    TEXT NOT NULL,
                id              TEXT NOT NULL,
                session_id      TEXT NOT NULL,
                kind            TEXT NOT NULL CHECK (kind IN ('agent', 'external')),
                target          TEXT NOT NULL,
                task_id         TEXT NOT NULL DEFAULT '',
                objective       TEXT NOT NULL,
                acknowledgement TEXT NOT NULL DEFAULT '',
                created_at      TEXT NOT NULL,
                created_by      TEXT NOT NULL,
                reported_at     TEXT,
                PRIMARY KEY (user_id, workspace_id, id)
            )
            """,
            """
            CREATE INDEX assistant_handoffs_by_session
                ON assistant_handoffs (user_id, workspace_id, session_id, created_at)
            """,
            """
            CREATE TABLE workspace_marks (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                local_only   INTEGER NOT NULL DEFAULT 0 CHECK (local_only IN (0, 1)),
                updated_at   TEXT NOT NULL,
                updated_by   TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id)
            )
            """,
            "PRAGMA user_version = 22",
        ),
    ),
    # v0.8 slice 4, review fixes (ADR-0024, section 19.10, decisions 95 and
    # 102). Two columns, no table.
    #
    # ``assistant_progress.anchor`` says *which* session a mark belongs to:
    # a digest of the identity (position, run, time; no text) of the last
    # message a summary covers. A session that was deleted and begun again,
    # or rewound and continued, has another message at that position, and
    # its old summaries are then not used however long it grows. '' is a
    # mark written before the column existed: it is held to the count alone.
    #
    # ``assistant_pieces.role`` says who wrote a recalled piece (``person``
    # or ``assistant``), so that the harness can say it on the delimiter
    # line instead of inside the text. '' is a piece stored before the
    # column existed: a whole turn with its labels in the text.
    #
    # A version 22 database is read as it is by a store that only looks:
    # no statement of a looking store names either column
    # (sqlite_agents.READABLE_VERSIONS).
    Migration(
        version=23,
        name="assistant: whose session a summary mark is, and who wrote a recalled piece",
        statements=(
            "ALTER TABLE assistant_progress ADD COLUMN anchor TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE assistant_pieces ADD COLUMN role TEXT NOT NULL DEFAULT '' "
            "CHECK (role IN ('', 'person', 'assistant'))",
            "PRAGMA user_version = 23",
        ),
    ),
    # v0.8 slice 8: workspaces as tenants (ADR-0024, section 9; 9.5 is what was built).
    #
    # ``workspace_members``: an operating-system account and one of four
    # roles, per workspace. ``account_key`` is the name without regard to
    # case (:func:`vanthor.memory.members.account_key`) and is the key, so
    # one account is on a list once however it is spelled. A workspace with
    # no row has no list, and behaves as it did before the table existed.
    #
    # ``workspace_rules``: one row per workspace for what it states beside
    # its members. ``four_eyes``: who created or queued a thing does not
    # approve its gates. ``audit_keep_days``: how long audit records are
    # meant to be kept, which is reported and never enforced (nothing
    # deletes an audit record).
    #
    # ``agent_tasks.queued_by``: the actor that put a task in the queue, so
    # that the four-eyes rule has a second account to compare with. '' is a
    # task from before the column existed: nothing is recorded for it, and
    # nothing is compared.
    #
    # A version 23 database is read as it is by a store that only looks: no
    # statement of a looking store names the column or either table without
    # asking first whether it is there (sqlite_agents.READABLE_VERSIONS).
    Migration(
        version=24,
        name="workspaces as tenants: members, rules, and who queued a task",
        statements=(
            """
            CREATE TABLE workspace_members (
                user_id      TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                account_key  TEXT NOT NULL,
                account      TEXT NOT NULL,
                role         TEXT NOT NULL
                             CHECK (role IN ('owner', 'operator', 'requester', 'auditor')),
                added_at     TEXT NOT NULL,
                added_by     TEXT NOT NULL,
                PRIMARY KEY (user_id, workspace_id, account_key)
            )
            """,
            """
            CREATE TABLE workspace_rules (
                user_id         TEXT    NOT NULL,
                workspace_id    TEXT    NOT NULL,
                four_eyes       INTEGER NOT NULL DEFAULT 0 CHECK (four_eyes IN (0, 1)),
                audit_keep_days INTEGER
                                CHECK (audit_keep_days IS NULL
                                       OR audit_keep_days BETWEEN 1 AND 36500),
                updated_at      TEXT    NOT NULL,
                updated_by      TEXT    NOT NULL,
                PRIMARY KEY (user_id, workspace_id)
            )
            """,
            "ALTER TABLE agent_tasks ADD COLUMN queued_by TEXT NOT NULL DEFAULT ''",
            "PRAGMA user_version = 24",
        ),
    ),
    Migration(
        version=25,
        name="forge: bind queued stages to agent revisions",
        statements=(
            "ALTER TABLE forge_stages ADD COLUMN agent_revision TEXT NOT NULL DEFAULT ''",
            "PRAGMA user_version = 25",
        ),
    ),
    Migration(
        version=26,
        name="forge: pending checkout write batches",
        statements=(
            "CREATE TABLE forge_write_intents ("
            "user_id TEXT NOT NULL, workspace_id TEXT NOT NULL, assignment_id TEXT NOT NULL, "
            "batch_id TEXT NOT NULL, writes TEXT NOT NULL, "
            "PRIMARY KEY (user_id, workspace_id, assignment_id))",
            "PRAGMA user_version = 26",
        ),
    ),
    Migration(
        version=27,
        name="agents: tool calls that may have changed something (ADR-0031)",
        statements=(
            # One row per call of a tool that is not read-only, written
            # before its handler starts. ``outcome`` is '' while the call is
            # open, then 'answered' or 'unknown'. A row that stays '' is a
            # call nobody saw the end of. No arguments and no result: a
            # fact about a call, not its content.
            """
            CREATE TABLE agent_task_effects (
                user_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                run INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                execution_id TEXT NOT NULL,
                tool_call_id TEXT NOT NULL,
                tool TEXT NOT NULL,
                plugin TEXT NOT NULL DEFAULT '',
                repeat_safe INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                outcome TEXT NOT NULL DEFAULT '',
                code TEXT NOT NULL DEFAULT '',
                reviewed_at TEXT,
                reviewed_by TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (user_id, workspace_id, task_id, run, seq),
                FOREIGN KEY (user_id, workspace_id, task_id)
                    REFERENCES agent_tasks (user_id, workspace_id, id)
            )
            """,
            "PRAGMA user_version = 27",
        ),
    ),
)
LATEST_VERSION = MIGRATIONS[-1].version

_SQL_SESSION_COLUMNS = "id, title, created_at, updated_at, message_count, revision"
_SQL_GET_SESSION = (
    f"SELECT {_SQL_SESSION_COLUMNS} FROM sessions "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_LIST_SESSIONS = (
    f"SELECT {_SQL_SESSION_COLUMNS} FROM sessions "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY touch_seq DESC LIMIT ?"
)
# "Most recently used" is a counter, not a timestamp: two writes can share a
# timestamp on a coarse clock, and a counter can't tie. It only ever orders
# sessions inside one scope, so it is counted per scope.
_SQL_NEXT_TOUCH = (
    "SELECT COALESCE(MAX(touch_seq), 0) + 1 FROM sessions WHERE user_id = ? AND workspace_id = ?"
)
_SQL_INSERT_SESSION = (
    "INSERT INTO sessions "
    "(user_id, workspace_id, id, title, created_at, updated_at, touch_seq, message_count) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, 0)"
)
_SQL_TOUCH_SESSION = (
    "UPDATE sessions SET updated_at = ?, touch_seq = ?, message_count = ?, revision = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_RENAME_SESSION = (
    "UPDATE sessions SET title = ? WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_DELETE_SESSION = "DELETE FROM sessions WHERE user_id = ? AND workspace_id = ? AND id = ?"
_SQL_SESSION_REVISION = (
    "SELECT revision FROM sessions WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_LOAD_MESSAGES = (
    "SELECT position, execution_id, created_at, role, content FROM messages "
    "WHERE user_id = ? AND workspace_id = ? AND session_id = ? ORDER BY position"
)
_SQL_MESSAGE_TURNS = (
    "SELECT position, execution_id FROM messages "
    "WHERE user_id = ? AND workspace_id = ? AND session_id = ? ORDER BY position"
)
_SQL_INSERT_MESSAGE = (
    "INSERT INTO messages "
    "(user_id, workspace_id, session_id, position, execution_id, created_at, role, content) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
_SQL_DELETE_MESSAGES_FROM = (
    "DELETE FROM messages "
    "WHERE user_id = ? AND workspace_id = ? AND session_id = ? AND position >= ?"
)


def _now() -> datetime:
    return datetime.now(UTC)


def _new_revision() -> str:
    """A fresh revision token. Random, so it can't repeat.

    A counter would: delete a session at revision 2, create it again, append
    twice, and it is at revision 2 once more with different messages.
    """
    return uuid.uuid4().hex


# What the other SQLite adapter (``memory/sqlite_knowledge.py``) annotates its
# helpers with, so that this stays the only module that imports ``sqlite3``.
Connection = sqlite3.Connection


# What a look says when a writer stopped in the middle of a write (a crash, a
# power cut) and left its rollback journal behind. A file opened for reading
# only can't play the journal back, and reading the half-written pages would
# show a state that never existed, so SQLite refuses and so does the look.
HOT_JOURNAL_MESSAGE = (
    "a writer stopped mid-write, and a command that only looks changes nothing, so it "
    "can't repair that. The next writing command recovers it: `vanthor agents run-due` "
    "does, also with nothing to run"
)


def _is_hot_journal(exc: sqlite3.Error) -> bool:
    return getattr(exc, "sqlite_errorname", "") == "SQLITE_READONLY_ROLLBACK"


def read_only_uri(path: PurePath, *, label: str = "database") -> str:
    """The SQLite URI that opens the file at ``path`` for reading only.

    ``path`` must be absolute (:class:`SQLiteDatabase` resolves it first).
    ``as_uri`` writes a Windows drive as ``file:///C:/...`` and
    percent-encodes what a URI gives a meaning to (``?``, ``#``, ``%``, a
    space, anything not ASCII), and SQLite decodes it again, so a directory
    named ``reports #3`` or ``what?`` opens like any other.

    **A network share (a UNC path) is refused**, in words. Its URI has the
    host where SQLite accepts only nothing or ``localhost``, and the
    spelling that is said to get around that (four slashes) can't be tested
    on anything this project runs on. A refusal that names the way out is
    better than a look that may open something else (decision 63).
    """
    if isinstance(path, PureWindowsPath) and path.drive.startswith("\\\\"):
        raise StorageError(
            f"the {label} at {path} is on a network share, which a command that only looks "
            "can't open for reading only: map the share to a drive letter, or copy the file"
        )
    return f"{path.as_uri()}?mode=ro"


def recover(path: Path) -> None:
    """Let SQLite finish what a writer that stopped mid-write left behind.

    Called first by a command that writes anyway (the worker). A rollback
    journal next to the file is the sign. Opening the file read-write and
    reading from it is all it takes: SQLite sees that nobody holds the
    journal, plays it back and removes it. While a live writer holds it,
    nothing is touched. Every failure is left for the command's own first
    statement to report: this is a courtesy, not a check.
    """
    if not (path.is_file() and path.with_name(path.name + "-journal").is_file()):
        return
    with (
        contextlib.suppress(sqlite3.Error),
        contextlib.closing(
            sqlite3.connect(path, timeout=DEFAULT_BUSY_TIMEOUT_SECONDS, isolation_level=None)
        ) as connection,
    ):
        connection.execute("BEGIN")
        _user_version(connection)
        connection.execute("COMMIT")


class SQLiteDatabase:
    """One SQLite file: where it is, how it is opened, and its schema version.

    Shared by the stores that keep their tables in the file. It never keeps a
    connection open. ``label`` is how error messages name the file.

    ``read_only`` is for a command that only looks (ADR-0020, section 11.7):
    such a database opens no write transaction, and **the file itself is
    opened for reading only** (``mode=ro``, ADR-0024 decision 63), with
    ``PRAGMA query_only`` on top. ``query_only`` alone was not enough: it
    refuses statements that write, but a read-write connection still rolls
    a crashed writer's journal back into the file and checkpoints a
    write-ahead log when it closes, and creates the file when it is not
    there. A file opened ``mode=ro`` can do none of the three. What follows
    from it: after a writer stopped mid-write, a look fails with a sentence
    that says so (:data:`HOT_JOURNAL_MESSAGE`) until a command that writes
    has repaired the file (:func:`recover`). Its owner does not call
    :meth:`prepare`, so the file is read at the schema version it has.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        label: str = "session database",
        read_only: bool = False,
    ) -> None:
        self._path = Path(path)
        self._busy_timeout = busy_timeout_seconds
        self._label = label
        self._read_only = read_only

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def path(self) -> Path:
        return self._path

    def prepare(self) -> None:
        """Create the directory and file if needed and bring the schema up to date."""
        if self._read_only:
            raise StorageError(f"the {self._label} at {self._path} was opened for reading only")
        try:
            # Private to the user where the platform has file modes. An
            # existing directory keeps the mode its owner gave it.
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(
                f"can't create the data directory {self._path.parent}: {exc.strerror or exc}"
            ) from exc
        self._migrate()
        with contextlib.suppress(OSError):
            self._path.chmod(0o600)

    @contextlib.contextmanager
    def transaction(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        """One connection, one transaction, then closed: whatever happens.

        Every ``sqlite3`` failure leaves here as a :class:`StorageError`. The
        SQLite message is kept (``database is locked``, ``file is not a
        database``): it names the problem and never contains stored text.
        """
        if self._read_only:
            if write:
                raise StorageError(f"the {self._label} at {self._path} was opened for reading only")
            if not self._path.is_file():
                # For the plain sentence. What keeps a look from creating a
                # file is ``mode=ro`` below, also when the file goes away
                # between this line and the next.
                raise StorageError(f"there is no {self._label} at {self._path}")
        try:
            # isolation_level=None is autocommit: transactions begin and end
            # only where this module says so.
            with contextlib.closing(self._connect()) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                if self._read_only:
                    connection.execute("PRAGMA query_only = ON")
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield connection
                except BaseException:
                    with contextlib.suppress(sqlite3.Error):
                        connection.execute("ROLLBACK")
                    raise
                connection.execute("COMMIT")
        except sqlite3.Error as exc:
            if self._read_only and _is_hot_journal(exc):
                raise StorageError(
                    f"the {self._label} at {self._path} can't be read now: {HOT_JOURNAL_MESSAGE}"
                ) from exc
            raise StorageError(f"the {self._label} at {self._path} failed: {exc}") from exc

    def _connect(self) -> sqlite3.Connection:
        if not self._read_only:
            return sqlite3.connect(self._path, timeout=self._busy_timeout, isolation_level=None)
        try:
            resolved = self._path.resolve()
        except OSError as exc:
            raise StorageError(
                f"the {self._label} at {self._path} can't be found: {exc.strerror or exc}"
            ) from exc
        return sqlite3.connect(
            read_only_uri(resolved, label=self._label),
            uri=True,
            timeout=self._busy_timeout,
            isolation_level=None,
        )

    @contextlib.contextmanager
    def step(self, connection: sqlite3.Connection) -> Iterator[None]:
        """One part of a write transaction that may fail without the rest.

        A savepoint: what the block wrote is undone if it raises, and what
        the transaction wrote before it stays. A ``sqlite3`` failure leaves
        here as a :class:`StorageError`, like one from :meth:`transaction`,
        so the caller can report it and go on with the next part. (Only this
        module may name ``sqlite3``, so only it can catch one.)
        """
        connection.execute("SAVEPOINT step")
        try:
            yield
        except BaseException as exc:
            # Back to where the step began, and then the savepoint itself is
            # given up: what remains is the transaction as it was before.
            connection.execute("ROLLBACK TO step")
            connection.execute("RELEASE step")
            if isinstance(exc, sqlite3.Error):
                raise StorageError(f"the {self._label} at {self._path} failed: {exc}") from exc
            raise
        connection.execute("RELEASE step")

    def _migrate(self) -> None:
        with self.transaction(write=False) as connection:
            version = _user_version(connection)
        if version > LATEST_VERSION:
            # Written by a newer VANTHOR. Its tables may mean something this
            # code doesn't know, so it is left alone.
            raise StorageError(
                f"the {self._label} at {self._path} has schema version {version}, and this "
                f"VANTHOR only knows versions up to {LATEST_VERSION}: upgrade VANTHOR to use it"
            )
        for migration in MIGRATIONS:
            if migration.version <= version:
                continue
            with self.transaction(write=True) as connection:
                # Read again now that the write lock is held: another process
                # may have applied this migration while this one waited.
                if _user_version(connection) >= migration.version:
                    continue
                for statement in migration.statements:
                    connection.execute(statement)
                if _user_version(connection) != migration.version:
                    raise StorageError(
                        f"migration {migration.version} ({migration.name}) "
                        "did not set its schema version"
                    )


class SQLiteSessionStore:
    """A :class:`~vanthor.memory.store.SessionStore` in one SQLite file.

    Creating the store creates the file (and its directory) if needed and
    brings the schema up to date. It never keeps a connection open.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
        clean: Callable[[str], str] | None = None,
    ) -> None:
        self._database = SQLiteDatabase(path, busy_timeout_seconds=busy_timeout_seconds)
        self._clean = clean
        self._clock = clock
        self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    # ================================================================ plumbing
    def _transaction(self, *, write: bool) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        return self._database.transaction(write=write)

    def _get(self, connection: sqlite3.Connection, scope: Scope, sid: str) -> SessionRecord | None:
        row = connection.execute(
            _SQL_GET_SESSION, (scope.user_id, scope.workspace_id, sid)
        ).fetchone()
        return None if row is None else _session_record(scope, row, self._clean)

    def _touch(
        self, connection: sqlite3.Connection, scope: Scope, sid: str, *, message_count: int
    ) -> None:
        (touch,) = connection.execute(
            _SQL_NEXT_TOUCH, (scope.user_id, scope.workspace_id)
        ).fetchone()
        connection.execute(
            _SQL_TOUCH_SESSION,
            (
                self._clock().isoformat(),
                touch,
                message_count,
                # Only ever called because the messages changed.
                _new_revision(),
                scope.user_id,
                scope.workspace_id,
                sid,
            ),
        )

    # ================================================================ reading
    def get_session(self, scope: Scope, session_id: str) -> SessionRecord | None:
        with self._transaction(write=False) as connection:
            return self._get(connection, scope, session_id)

    def list_sessions(self, scope: Scope, *, limit: int = 50) -> tuple[SessionRecord, ...]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        with self._transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_LIST_SESSIONS, (scope.user_id, scope.workspace_id, limit)
            ).fetchall()
        return tuple(_session_record(scope, row, self._clean) for row in rows)

    def load_messages(self, scope: Scope, session_id: str) -> tuple[StoredMessage, ...]:
        with self._transaction(write=False) as connection:
            rows = connection.execute(
                _SQL_LOAD_MESSAGES, (scope.user_id, scope.workspace_id, session_id)
            ).fetchall()
        return tuple(
            _stored_message(session_id, index, row, self._clean) for index, row in enumerate(rows)
        )

    def load_session(self, scope: Scope, session_id: str) -> LoadedSession:
        # One transaction, so the revision is the one these messages have.
        with self._transaction(write=False) as connection:
            record = self._get(connection, scope, session_id)
            rows = connection.execute(
                _SQL_LOAD_MESSAGES, (scope.user_id, scope.workspace_id, session_id)
            ).fetchall()
        return LoadedSession(
            messages=tuple(
                _stored_message(session_id, index, row, self._clean)
                for index, row in enumerate(rows)
            ),
            revision=NO_REVISION if record is None else record.revision,
        )

    # ================================================================ writing
    def _title(self, text: str) -> str:
        # Remove secrets before normalizing whitespace, then check the
        # normalized text before title_from can cut through a match.
        if self._clean is not None:
            text = self._clean(" ".join(self._clean(text).split()))
        return title_from(text)

    def append_messages(
        self,
        scope: Scope,
        session_id: str,
        *,
        execution_id: str,
        messages: Sequence[Message],
        expected_count: int,
        title: str,
        expected_revision: str | None = None,
    ) -> SessionRecord:
        if not messages:
            raise ValueError("a turn needs at least one message")
        if fullmatch(IDENTIFIER_PATTERN, session_id) is None:
            raise StorageError(
                "a session ID must be 1 to 64 letters, digits, dots, dashes or underscores, "
                "and start with a letter or a digit"
            )
        if any(message.role is Role.SYSTEM for message in messages):
            # The system prompt is supplied per request by the context
            # builder. It is not history, and stored data must never be able
            # to speak in its place.
            raise StorageError("system messages are never stored in a session")
        if self._clean is not None:
            messages = tuple(clean_message(message, self._clean) for message in messages)
        key = (scope.user_id, scope.workspace_id, session_id)
        with self._transaction(write=True) as connection:
            existing = self._get(connection, scope, session_id)
            current = 0 if existing is None else existing.message_count
            if current != expected_count:
                raise SessionConflict(
                    f"session {session_id} has {current} message(s), not the {expected_count} "
                    "this run started from: it was changed in the meantime"
                )
            revision = NO_REVISION if existing is None else existing.revision
            if expected_revision is not None and revision != expected_revision:
                # The same number of messages, and not the same messages: a
                # turn was rewound and another appended, or the session was
                # deleted and started again.
                raise SessionConflict(
                    f"session {session_id} is not the conversation this run started from: "
                    "it was rewound or rewritten in the meantime"
                )
            now = self._clock().isoformat()
            if existing is None:
                connection.execute(_SQL_INSERT_SESSION, (*key, self._title(title), now, now, 0))
            connection.executemany(
                _SQL_INSERT_MESSAGE,
                [
                    (
                        *key,
                        current + offset,
                        execution_id,
                        now,
                        message.role.value,
                        message.model_dump_json(),
                    )
                    for offset, message in enumerate(messages)
                ],
            )
            self._touch(connection, scope, session_id, message_count=current + len(messages))
            saved = self._get(connection, scope, session_id)
        if saved is None:  # pragma: no cover - it was written in this transaction
            raise StorageError(f"session {session_id} disappeared while it was being saved")
        return saved

    def rename_session(self, scope: Scope, session_id: str, title: str) -> bool:
        cleaned = self._title(title)
        if not cleaned:
            raise ValueError("a session title must not be empty")
        with self._transaction(write=True) as connection:
            cursor = connection.execute(
                _SQL_RENAME_SESSION, (cleaned, scope.user_id, scope.workspace_id, session_id)
            )
            return cursor.rowcount > 0

    def rewind_session(self, scope: Scope, session_id: str, *, turns: int = 1) -> int:
        if turns < 1:
            raise ValueError("turns must be at least 1")
        key = (scope.user_id, scope.workspace_id, session_id)
        with self._transaction(write=True) as connection:
            rows = connection.execute(_SQL_MESSAGE_TURNS, key).fetchall()
            cut = _turn_start(rows, turns)
            if cut is None:
                return 0
            removed = connection.execute(_SQL_DELETE_MESSAGES_FROM, (*key, cut)).rowcount
            self._touch(connection, scope, session_id, message_count=len(rows) - removed)
            return removed

    def delete_session(self, scope: Scope, session_id: str) -> bool:
        key = (scope.user_id, scope.workspace_id, session_id)
        with self._transaction(write=True) as connection:
            # Deleted explicitly as well as by ON DELETE CASCADE, so removing
            # a conversation doesn't depend on a pragma being switched on.
            connection.execute(_SQL_DELETE_MESSAGES_FROM, (*key, 0))
            return connection.execute(_SQL_DELETE_SESSION, key).rowcount > 0


def session_revision(connection: sqlite3.Connection, scope: Scope, session_id: str) -> str:
    """The revision a session has now, read **inside the caller's
    transaction**: :data:`~vanthor.memory.store.NO_REVISION` when there is
    no such session.

    For the stores that keep something made of a session's messages in the
    same file. Compared inside a write transaction with the revision the
    messages were read at, it says whether they are still those messages.
    The statement stays here: this module is the one that names the table.
    """
    row = connection.execute(
        _SQL_SESSION_REVISION, (scope.user_id, scope.workspace_id, session_id)
    ).fetchone()
    return NO_REVISION if row is None else str(row[0])


def delete_session_at(
    connection: sqlite3.Connection, scope: Scope, session_id: str, *, revision: str
) -> int:
    """**Inside the caller's write transaction**, delete a session and its
    messages if the session is still at ``revision``. Returns how many
    messages went.

    For a deletion that is more than this store's rows (``vanthor memory
    forget --session`` also deletes what the assistant made of the turns):
    the caller owns the transaction, so both parts are committed together or
    not at all.

    ``revision`` is what the caller was shown: the token of the session it
    read, or :data:`~vanthor.memory.store.NO_REVISION` when there was no
    session. Anything else by now (messages added, rewound, rewritten, or a
    session begun where there was none) raises :class:`SessionConflict`
    before a row is touched: a yes to one conversation is not a yes to
    another of the same name.
    """
    if session_revision(connection, scope, session_id) != revision:
        raise SessionConflict(
            f"session {session_id} is not the conversation this command read: "
            "it was changed in the meantime"
        )
    key = (scope.user_id, scope.workspace_id, session_id)
    removed = connection.execute(_SQL_DELETE_MESSAGES_FROM, (*key, 0)).rowcount
    connection.execute(_SQL_DELETE_SESSION, key)
    return int(removed)


def schema_version(connection: sqlite3.Connection) -> int:
    """The schema version of the database ``connection`` is open on. For a
    store that reads a database it has not brought up to date."""
    return _user_version(connection)


def _user_version(connection: sqlite3.Connection) -> int:
    (version,) = connection.execute("PRAGMA user_version").fetchone()
    return int(version)


def _turn_start(rows: Sequence[tuple[int, str]], turns: int) -> int | None:
    """The position where the last ``turns`` turns begin, or None with no rows.

    A turn is a run of consecutive messages added by one execution.
    """
    cut: int | None = None
    previous: str | None = None
    remaining = turns
    for position, execution_id in reversed(rows):
        if execution_id != previous:
            if remaining == 0:
                break
            remaining -= 1
            previous = execution_id
        cut = position
    return cut


def _timestamp(value: object) -> datetime:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise StorageError("a stored timestamp is not a valid date and time") from exc


def _session_record(
    scope: Scope, row: tuple[object, ...], clean: Callable[[str], str] | None
) -> SessionRecord:
    session_id, title, created_at, updated_at, message_count, revision = row
    try:
        return SessionRecord(
            id=str(session_id),
            scope=scope,
            title=clean(str(title)) if clean else str(title),
            created_at=_timestamp(created_at),
            updated_at=_timestamp(updated_at),
            message_count=message_count,  # type: ignore[arg-type]  # validated by the model
            revision=revision,  # type: ignore[arg-type]  # validated by the model
        )
    except ValidationError as exc:
        raise StorageError("a stored session record is not valid") from exc


def _stored_message(
    session_id: str, index: int, row: tuple[object, ...], clean: Callable[[str], str] | None
) -> StoredMessage:
    """Turn a row back into a message, trusting nothing about it.

    The file may have been edited since VANTHOR wrote it. The error names the
    position and never the content.
    """
    position, execution_id, created_at, role, content = row
    where = f"message {index} of session {session_id}"
    if position != index:
        raise StorageError(f"{where} is missing: the stored positions have a gap")
    try:
        message = Message.model_validate_json(str(content))
    except ValidationError as exc:
        raise StorageError(f"{where} is not a valid stored message") from exc
    if message.role is Role.SYSTEM or message.role.value != role:
        raise StorageError(f"{where} has a role that can't come from storage")
    return StoredMessage(
        position=index,
        execution_id=str(execution_id),
        created_at=_timestamp(created_at),
        message=clean_message(message, clean) if clean else message,
    )
