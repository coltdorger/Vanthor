"""The SQLite agent registry and task queue (ADR-0020).

Agents, their tasks and every attempt at one, in the same file as sessions,
knowledge, policies, the audit log and the usage ledger (migrations 7 to 10
in :mod:`vanthor.memory.sqlite`). The connection rules are that module's: one
connection per operation, explicit transactions, bound parameters only, the
scope in every key and every statement.

What is specific to this store:

* **A claim happens under the write lock.** :meth:`SQLiteAgentStore.claim`
  begins with ``BEGIN IMMEDIATE``, then reads the task, then writes the
  claim. Two workers that go for the same task are served one after the
  other, and the second one finds it ``running``.
* **Every write by a worker names its lease token.** The token is compared
  inside the transaction that writes. A worker whose lease was recovered
  holds a token the task no longer has, so its report changes nothing.
* **Whatever happens to a task leaves an audit record**, written in the same
  transaction by the function that extends the chain for a policy change.
  A task can't be claimed, finished, recovered, cancelled or retried without
  one, because a failed insert rolls the whole change back.
* **A task that ends sets off its agent's triggers in the same write**
  (slice 3, :func:`fire_triggers`). Each trigger is a step of its own in
  that transaction: one that can't be handled is undone and reported, and
  never keeps the task's ending from being recorded. The bounds on a chain
  of triggers are checked here, under the write lock, from what the task
  that ended carries.
* **Rows are untrusted when read back.** A stored agent configuration that
  does not validate is a storage error, never a default: the default might
  allow what the stored one did not.
* **Timestamps that SQL compares have one width.** ``available_at`` and
  ``lease_expires_at`` are compared as text, so they are always written in
  UTC with microseconds.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import StorageError
from vanthor.memory.agents import (
    ABANDONED,
    COMPLETED,
    DEDUPE_KEY_PATTERN,
    DEFAULT_LEASE_SECONDS,
    DEFAULT_RETRY_DELAY_SECONDS,
    DEFAULT_TREND_PERIODS,
    FINAL_STATUSES,
    HAND_BACK_CODES,
    HANDED_BACK_TOO_OFTEN,
    LEASE_EXPIRED,
    LEASE_GRACE_SECONDS,
    MAX_ATTEMPTS,
    MAX_CHAIN_DEPTH,
    MAX_CHAIN_TASKS,
    MAX_HAND_BACKS,
    MAX_LEASE_SECONDS,
    MAX_OBJECTIVE_CHARS,
    MAX_RESULT_CHARS,
    MAX_TREND_PERIODS,
    MAX_TRIGGERS_PER_SOURCE,
    MIN_LEASE_SECONDS,
    ORPHAN_REASONS,
    PARENT_COMPLETED,
    RUNNING,
    TASK_STATUSES,
    TREE_CANCELLED,
    AgentConfig,
    AgentMetrics,
    AgentRecord,
    AgentStatus,
    AgentTrend,
    Claim,
    DedupeKeyPruned,
    Enqueued,
    Finished,
    Fired,
    QueueOverview,
    Recovered,
    RunRecord,
    TaskOutcome,
    TaskRecord,
    TaskStatus,
    TreeCancelled,
    TrendBy,
    TrendPeriod,
    TriggerNotice,
    TriggerNoticeKind,
    bucket_start,
    period_starts,
)
from vanthor.memory.audit import (
    AGENT_CHANGED,
    AGENT_CREATED,
    KNOWLEDGE_PROPOSAL_SKIPPED,
    KNOWLEDGE_PROPOSED,
    TASK_CANCELLED,
    TASK_CLAIMED,
    TASK_ENQUEUED,
    TASK_FINISHED,
    TASK_LEASE_EXPIRED,
    TASK_REQUEUED,
    TRIGGER_SKIPPED,
    VERIFICATION_SKIPPED,
    VERIFICATION_VERDICT,
    AuditEntry,
)
from vanthor.memory.delegation import MAX_TREE_TASKS, Authority, DelegationRecord
from vanthor.memory.effects import EFFECT_UNKNOWN, EffectsUnreviewed
from vanthor.memory.knowledge import content_hash
from vanthor.memory.proposals import (
    MAX_PENDING_PROPOSALS,
    PROPOSAL_ACTOR,
    ProposalSkip,
    proposal_text,
    why_not_text,
)
from vanthor.memory.sqlite import (
    DEFAULT_BUSY_TIMEOUT_SECONDS,
    LATEST_VERSION,
    Connection,
    SQLiteDatabase,
    schema_version,
)
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope
from vanthor.memory.triggers import TriggerRecord
from vanthor.memory.verification import (
    VERIFICATION_ACTOR,
    VERIFICATION_OBJECTIVE,
    VERIFIER_WITHDRAWN,
    SkipReason,
    checking_ceiling,
    new_verdict_token,
    parse_verdict,
)

# Who the audit log names for what a worker did to a task. Like ``runtime``,
# it is the harness speaking, not a person.
WORKER_ACTOR = "worker"
# Who the audit log names for a task a trigger queued, and for a trigger that
# queued nothing. A person stored the trigger (that is its own record), and
# the trigger queued the task.
TRIGGER_ACTOR = "trigger"
WORKER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
MAX_LIST_LIMIT = 1000
MAX_RETRY_DELAY_SECONDS = 7 * 24 * 3600.0

_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"

_SQL_AGENT_COLUMNS = "id, status, config, revision, created_at, updated_at"
_SQL_GET_AGENT = (
    f"SELECT {_SQL_AGENT_COLUMNS} FROM agents "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_LIST_AGENTS = (
    f"SELECT {_SQL_AGENT_COLUMNS} FROM agents "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY id"
)
_SQL_INSERT_AGENT = (
    "INSERT INTO agents (user_id, workspace_id, id, status, config, revision, created_at, "
    "updated_at) VALUES (?, ?, ?, 'enabled', ?, ?, ?, ?)"
)
_SQL_UPDATE_AGENT = (
    "UPDATE agents SET status = ?, config = ?, revision = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND revision = ?"
)

_SQL_TASK_COLUMNS = (
    "id, agent_id, objective, status, attempts, max_attempts, runs, available_at, created_at, "
    "updated_at, started_at, finished_at, lease_owner, lease_expires_at, execution_id, result, "
    "error_code, error_message, hand_backs, dedupe_key, schedule_id, scheduled_for, "
    "trigger_id, source_task_id, chain_root, chain_depth"
)
_SQL_GET_TASK = (
    f"SELECT {_SQL_TASK_COLUMNS} FROM agent_tasks "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# The token and the hard end of a claim. Read only to compare and to bound an
# extension: neither is ever part of a record handed to a caller.
_SQL_GET_LEASE = (
    "SELECT status, lease_token, lease_deadline FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_LIST_TASKS = (
    f"SELECT {_SQL_TASK_COLUMNS} FROM agent_tasks "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND (? IS NULL OR status = ?) "
    "AND (? IS NULL OR agent_id = ?) ORDER BY queue_seq DESC LIMIT ?"
)
# First in, first out, among the tasks whose time has come and whose agent a
# person has not disabled.
# No LIMIT: the reader takes rows until one is of an agent it does not skip,
# and stops there. The rows come off the index in order, one at a time.
# For a store that only looks (``read_only``): the same two statements for a
# database that has not had a later migration. Every column a later
# migration added has a constant default, so a reader names that default
# where the column is not there yet, and gets the row the migration would
# have made. Version 7 is slice 1 (no key, no schedule), version 8 is
# slice 2 (no trigger, no chain).
OLDEST_READABLE_VERSION = 7
# Every version a look can read, and how. 7 and 8 have statements of their
# own below. 9 is read with the newest statements: migration 10 added a
# column to the usage ledger and a table of pruned keys, and no statement a
# look uses names either (ADR-0020, section 12.7). Whoever adds migration 11
# decides again, and a test fails until this says how version 10 is read.
# Version 10 is read as it is too (ADR-0021, section 11): migration 11 added
# one table, ``agent_delegations``, and changed no column. A look at a
# version 10 database uses the statements of before that table existed
# where today's name it (:data:`_SQL_NEXT_DUE_BEFORE_11`), and treats the
# database as having no delegations, which is true of it.
# Version 11 is read as it is as well (ADR-0021, section 15.7). Migration
# 12 added two columns, each with a default that means "as before": a
# deadline for waiting on a delegation's row (NULL: none) and a second agent
# on a ledger row ('': none). A look at a version 11 database uses the
# statements of before those columns where today's name one
# (:data:`_SQL_NEXT_DUE_OF_11`, the delegation's columns, an agent's runs in
# the ledger), and finds no deadline and no second agent, which is true of
# such a database.
# Version 12 is read as it is too (ADR-0021, section 17.8). Migration 13
# added one column with a default that means "as before" (``verifies``: ''
# for a task that checks nothing) and one table (``agent_verdicts``). A
# look at a version 12 database selects ``'' AS verifies`` and finds no
# check and no verdict, which is true of such a database. No statement of
# the queue itself (which task is due, the claim) names either.
# Version 13 is read as it is too (ADR-0021, section 18.6). Migration 14
# added one table, ``knowledge_proposals``, and changed no column. A look
# at a version 13 database finds no proposal, which is true of it, and no
# statement of the queue or of delegation names the table. (The other
# half of the slice, answers that disagree, needs no schema at all: it is
# worked out from rows a version 11 database already has.)
# Version 14 is read as it is too (ADR-0022, slice 1, section 15.6).
# Migration 15 added two tables, ``forge_repos`` and ``forge_assignments``,
# and changed no column. A look at a version 14 database finds no
# repository and no assignment, which is true of it, and no statement of
# the queue, of delegation or of proposals names either table.
# Version 15 is read as it is too (ADR-0022, slice 2, section 16.8).
# Migration 16 added one table, ``forge_changes``, and changed no column. A
# look at a version 15 database finds no change set, which is true of it:
# nothing could write a file before the table existed.
# Version 16 is read as it is too (ADR-0022, slice 3, section 17.8).
# Migration 17 added one table, ``forge_stages``, and changed no column. A
# look at a version 16 database finds no stage, which is true of it: no
# approval could queue a task before the table existed.
# Version 17 is read as it is too (ADR-0022, slice 4, section 18.9).
# Migration 18 added one table, ``forge_reviews``, and one column of the
# usage ledger with a default that means "as before" (``assignment_id``:
# '' for a run that is no stage of an assignment). A look at a version 17
# database finds no review and no spending of an assignment, which is true
# of it: nothing queued a reviewer and no limit was enforced before.
# Version 18 is read as it is too (ADR-0022, slice 5, section 20.9).
# Migration 19 added two tables, ``forge_remotes`` and ``forge_pushes``, and
# changed no column. A look at a version 18 database finds no linked GitHub
# repository and no push, which is true of it: nothing could push before
# the tables existed.
# Version 19 is read as it is too (ADR-0022, slice 6, section 21.8).
# Migration 20 added two tables, ``forge_checks`` and ``forge_rounds``, and
# changed no column. A look at a version 19 database finds no CI result and
# no fix round, which is true of it: nothing read one before the tables
# existed.
# Version 20 is read as it is too (ADR-0024, slice 3, decision 23).
# Migration 21 added one column, ``usage_models.route``, and no table. No
# statement a looking store runs names it: the one reader is
# ``vanthor usage --by route``, which asks for the version itself. A look at
# a version 20 database finds no route on any usage line, which is true of
# it: nothing labelled a call before the column existed.
# Version 21 is read as it is too (ADR-0024, slice 4, decision 83).
# Migration 22 added the assistant's tables and the local-only mark, and
# changed no column. No statement a looking store of the queue, of Forge or
# of the operator view names one of them. A look at a version 21 database
# finds no fact, no summary, no hand-off and no local-only mark, which is
# true of it: nothing could store one before the tables existed.
# Version 22 is read as it is too (ADR-0024, slice 4, decision 95).
# Migration 23 added two columns (the anchor of a summary mark, the role of
# a recalled piece: both in the assistant's tables) and no table. The statements that name them
# are run only by ``vanthor chat``, whose store migrates before it reads. A
# look at a version 22 database finds every recalled piece without a role
# and every summary mark without an anchor, which is true of it.
# Version 23 is read as it is too (ADR-0024, slice 8, decision 107).
# Migration 24 added the members list, the workspace's rules and one column,
# ``agent_tasks.queued_by``. No statement a looking store runs names the
# column: it is written by ``insert_task`` in a statement of its own that
# asks for the version first, and read by two that do the same (the
# four-eyes rule and ``vanthor report``). A look at a version 23 database finds no
# members list and no rule, which is true of it.
# Before migration 25 every existing Forge stage lacks a confirmed revision.
# Version 26 is read as it is too (ADR-0031). Migration 27 added one table,
# the recorded tool calls of a task. Every statement that names it asks for
# the version first. A look at a version 26 database finds no recorded
# call, which is true of it: nothing could record one.
READABLE_VERSIONS: frozenset[int] = frozenset(
    {7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27}
)
# The schema version from which a task's tool calls that may change
# something are recorded (ADR-0031).
EFFECTS_VERSION = 27
STAGE_REVISION_VERSION = 25
# The schema version from which a task says who queued it.
QUEUED_BY_VERSION = 24
# The schema version from which a task can have been delegated.
DELEGATION_VERSION = 11
# The schema version from which a delegation can carry a deadline for
# waiting, and a ledger row a second agent.
WAIT_VERSION = 12
# The schema version from which a task can check another task's answer.
VERIFY_VERSION = 13
# The schema version from which a delegated answer can be proposed as
# project knowledge.
PROPOSAL_VERSION = 14
# The schema version from which a repository can be registered and an
# assignment stored (ADR-0022).
FORGE_VERSION = 15
# The schema version from which an assignment can have a change set.
CHANGES_VERSION = 16
# The schema version from which an assignment can have stages: a planner's
# task, a plan, a coder's task.
STAGES_VERSION = 17
# The schema version from which an assignment's change set can be
# reviewed, and its cost limit is counted in the usage ledger.
REVIEWS_VERSION = 18
# The schema version from which a GitHub repository can be linked to a
# registration and an assignment's change set pushed (ADR-0022, slice 5).
PUSH_VERSION = 19
# The schema version from which CI results of a pushed commit can be
# stored and a fix round started (ADR-0022, slice 6).
CHECKS_VERSION = 20
_TASK_COLUMNS_BEFORE_8 = (
    "id, agent_id, objective, status, attempts, max_attempts, runs, available_at, created_at, "
    "updated_at, started_at, finished_at, lease_owner, lease_expires_at, execution_id, result, "
    "error_code, error_message, hand_backs"
)
_TASK_COLUMNS_OF_9 = "'' AS trigger_id, '' AS source_task_id, '' AS chain_root, 0 AS chain_depth"
_TASK_COLUMNS_V7 = (
    f"{_TASK_COLUMNS_BEFORE_8}, '' AS dedupe_key, '' AS schedule_id, NULL AS scheduled_for, "
    f"{_TASK_COLUMNS_OF_9}"
)
_TASK_COLUMNS_V8 = (
    f"{_TASK_COLUMNS_BEFORE_8}, dedupe_key, schedule_id, scheduled_for, {_TASK_COLUMNS_OF_9}"
)
_TASK_WHERE = "WHERE user_id = ? AND workspace_id = ? AND id = ?"
_TASKS_WHERE = (
    "WHERE user_id = ? AND workspace_id = ? AND (? IS NULL OR status = ?) "
    "AND (? IS NULL OR agent_id = ?) ORDER BY queue_seq DESC LIMIT ?"
)
_SQL_GET_TASK_V7 = f"SELECT {_TASK_COLUMNS_V7} FROM agent_tasks {_TASK_WHERE}"  # noqa: S608 - constants only
_SQL_GET_TASK_V8 = f"SELECT {_TASK_COLUMNS_V8} FROM agent_tasks {_TASK_WHERE}"  # noqa: S608 - constants only
_SQL_LIST_TASKS_V7 = f"SELECT {_TASK_COLUMNS_V7} FROM agent_tasks {_TASKS_WHERE}"  # noqa: S608 - constants only
_SQL_LIST_TASKS_V8 = f"SELECT {_TASK_COLUMNS_V8} FROM agent_tasks {_TASKS_WHERE}"  # noqa: S608 - constants only
_SQL_NEXT_DUE_BEFORE_11 = (
    "SELECT id, agent_id FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'queued' AND available_at <= ? "
    "AND (? IS NULL OR agent_id = ?) AND agent_id IN ("
    "SELECT id FROM agents WHERE user_id = ? AND workspace_id = ? AND status = 'enabled') "
    "ORDER BY queue_seq"
)
# The same, and not a task that waits for a child (ADR-0021): a task whose
# run delegated is back in the queue, and is not due while a task it
# delegated is still queued or running. Nothing wakes it: this is asked
# again at every look, so there is no moment at which a child has ended and
# its parent was not told. A child whose row is gone (a prune) holds nobody.
_SQL_NEXT_DUE_OF_11 = (
    "SELECT id, agent_id FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'queued' AND available_at <= ? "
    "AND (? IS NULL OR agent_id = ?) AND agent_id IN ("
    "SELECT id FROM agents WHERE user_id = ? AND workspace_id = ? AND status = 'enabled') "
    "AND id NOT IN ("
    "SELECT parent_task_id FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND task_id IN (SELECT id FROM agent_tasks WHERE user_id = ? AND workspace_id = ? "
    "AND status IN ('queued', 'running'))) "
    "ORDER BY queue_seq"
)
# The same, and a child holds its parent only until the deadline stored
# with its delegation (ADR-0021, section 15): ``wait_until`` is NULL for a
# child that is waited for until it is over, and a moment otherwise. Like
# the waiting itself, nothing wakes the task when the deadline passes: the
# question simply returns it from then on. The stamps are UTC text that
# sorts the way time does (:func:`_stamp`), as ``available_at`` is.
_SQL_NEXT_DUE = (
    "SELECT id, agent_id FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'queued' AND available_at <= ? "
    "AND (? IS NULL OR agent_id = ?) AND agent_id IN ("
    "SELECT id FROM agents WHERE user_id = ? AND workspace_id = ? AND status = 'enabled') "
    "AND id NOT IN ("
    "SELECT parent_task_id FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND (wait_until IS NULL OR wait_until > ?) "
    "AND task_id IN (SELECT id FROM agent_tasks WHERE user_id = ? AND workspace_id = ? "
    "AND status IN ('queued', 'running'))) "
    "ORDER BY queue_seq"
)
# Whether a task has a child that is not over and is still waited for. The
# claim asks this under the write lock: what a look saw may have changed
# since.
_SQL_OPEN_CHILD = (
    "SELECT 1 FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ? AND (wait_until IS NULL OR wait_until > ?) AND task_id IN ("
    "SELECT id FROM agent_tasks WHERE user_id = ? AND workspace_id = ? "
    "AND status IN ('queued', 'running')) LIMIT 1"
)
# The tasks one task delegated, in the order they were delegated, and what
# cancelling down a tree needs of each (no row: the task is gone).
_SQL_CHILD_IDS = (
    "SELECT task_id, wait_until FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ? ORDER BY rowid LIMIT ?"
)
_SQL_TASK_STATUS = (
    "SELECT status, agent_id, updated_at FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# Who delegated a task, and until when it is waited for (no row: nobody did).
_SQL_DELEGATED_FROM = (
    "SELECT parent_task_id, wait_until FROM agent_delegations "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
)
# The tasks one task delegated that are still queued, in queue order: what a
# look asks before it lets a task past its deadline go ahead of them.
_SQL_QUEUED_CHILDREN = (
    "SELECT id, agent_id, available_at FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'queued' AND id IN ("
    "SELECT task_id FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ?) ORDER BY queue_seq LIMIT ?"
)
# A running task can't be stopped from the store. What can be written is
# that it is not to be queued again: the word is kept in ``error_code``
# while the task runs (the write that ends the claim always replaces it,
# and a new claim clears it), and is read by ``finish`` and
# ``recover_expired`` under the write lock (ADR-0021, "Review fixes
# (slice 2)").
_SQL_MARK_RUNNING = (
    "UPDATE agent_tasks SET error_code = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'running'"
)
_ORPHAN_MESSAGES = {
    PARENT_COMPLETED: (
        "the task was not queued again: the task that delegated it completed without "
        "waiting for it any longer, and nobody would read what it answers"
    ),
    TREE_CANCELLED: (
        "the task was not queued again: its tree was cancelled while it was running "
        "(`vanthor agents cancel --tree`)"
    ),
}
# More rows than any tree can hold are not followed (64 is well past the
# tree's bound, and only bounds a walk over rows somebody edited).
_MAX_TREE_WALK = 64
# How many tasks one run of a task delegated. A run that delegated and
# completed does not complete its task: it goes back to the queue.
_SQL_DELEGATED_BY_RUN_OF_12 = (
    "SELECT COUNT(*) FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ? AND parent_run = ?"
)
# The same since tasks can check (ADR-0021, section 17): a check hangs under
# the task that waits for it and carries the number of the run that asked
# for the *work*. The harness queued it, the run did not, so it is not
# counted as something the run delegated.
_SQL_DELEGATED_BY_RUN = _SQL_DELEGATED_BY_RUN_OF_12 + " AND verifies = ''"
# What the end of a delegated task needs of its delegation's row: whether it
# is a check, and what a check of it would hang under.
_SQL_LINK = (
    "SELECT parent_task_id, parent_agent_id, parent_run, root_task_id, depth, "
    "payer_agent_id, authority, wait_until, verifies, verdict_token, created_at "
    "FROM agent_delegations WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
)
# The work one task delegated (never the checks under it), in the order it
# was delegated: whose work an answer may be built on.
_SQL_WORK_BELOW = (
    "SELECT task_id, agent_id FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND parent_task_id = ? AND verifies = '' ORDER BY rowid LIMIT ?"
)
# The queued checks one agent would run, and the queued checks of work one
# agent asked for: what a write that switches a verifier off, or changes
# who checks, ends in the same transaction (section 17, review fixes).
_SQL_QUEUED_CHECKS_BY = (
    "SELECT task_id, agent_id, parent_task_id, verifies FROM agent_delegations "
    "WHERE user_id = ? AND workspace_id = ? AND verifies != '' AND agent_id = ? "
    "AND task_id IN (SELECT id FROM agent_tasks WHERE user_id = ? AND workspace_id = ? "
    "AND status = 'queued') ORDER BY rowid"
)
_SQL_QUEUED_CHECKS_FOR = (
    "SELECT task_id, agent_id, parent_task_id, verifies FROM agent_delegations "
    "WHERE user_id = ? AND workspace_id = ? AND verifies != '' AND parent_agent_id = ? "
    "AND task_id IN (SELECT id FROM agent_tasks WHERE user_id = ? AND workspace_id = ? "
    "AND status = 'queued') ORDER BY rowid"
)
_SQL_CHECK_OF = (
    "SELECT task_id FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND verifies = ? LIMIT 1"
)
_SQL_AGENT_ABOVE = (
    "SELECT parent_task_id, parent_agent_id FROM agent_delegations "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
)
_SQL_COUNT_TREE = (
    "SELECT COUNT(*) FROM agent_delegations WHERE user_id = ? AND workspace_id = ? "
    "AND root_task_id = ?"
)
_SQL_INSERT_CHECK = (
    "INSERT INTO agent_delegations (user_id, workspace_id, task_id, agent_id, parent_task_id, "
    "parent_agent_id, parent_run, root_task_id, depth, payer_agent_id, authority, created_at, "
    "wait_until, verifies, verdict_token) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# Proposed knowledge (section 18). Whether this exact text was proposed
# before in this workspace, whatever became of it, how many proposals wait
# for a person, and the row itself.
_SQL_PROPOSAL_BY_HASH = (
    "SELECT id FROM knowledge_proposals WHERE user_id = ? AND workspace_id = ? "
    "AND content_hash = ? LIMIT 1"
)
_SQL_COUNT_PENDING_PROPOSALS = (
    "SELECT COUNT(*) FROM knowledge_proposals WHERE user_id = ? AND workspace_id = ? "
    "AND status = 'pending'"
)
_SQL_NEXT_PROPOSAL_SEQ = (
    "SELECT COALESCE(MAX(seq), 0) + 1 FROM knowledge_proposals "
    "WHERE user_id = ? AND workspace_id = ?"
)
_SQL_INSERT_PROPOSAL = (
    "INSERT INTO knowledge_proposals (user_id, workspace_id, id, task_id, agent_id, "
    "parent_task_id, parent_agent_id, root_task_id, text, content_hash, char_count, status, "
    "created_at, seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)"
)
_SQL_INSERT_VERDICT = (
    "INSERT INTO agent_verdicts (user_id, workspace_id, task_id, subject_task_id, verdict, "
    "parsed, reason, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
# The recorded calls of a task whose outcome is not known, of a tool that is
# not safe to repeat, that no person has looked at (ADR-0031). Of one run,
# or of every run of the task.
_SQL_UNRESOLVED_EFFECTS = (
    "SELECT run, seq, tool, code FROM agent_task_effects "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ? AND (? IS NULL OR run = ?) "
    "AND outcome != 'answered' AND repeat_safe = 0 AND reviewed_at IS NULL ORDER BY run, seq"
)
_SQL_REVIEW_EFFECTS = (
    "UPDATE agent_task_effects SET reviewed_at = ?, reviewed_by = ? "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ? "
    "AND outcome != 'answered' AND repeat_safe = 0 AND reviewed_at IS NULL"
)
_SQL_EXPIRED_TASKS = (
    "SELECT id FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'running' AND lease_expires_at <= ? "
    "ORDER BY queue_seq"
)
_SQL_NEXT_QUEUE_SEQ = (
    "SELECT COALESCE(MAX(queue_seq), 0) + 1 FROM agent_tasks WHERE user_id = ? AND workspace_id = ?"
)
_SQL_INSERT_TASK = (
    "INSERT INTO agent_tasks (user_id, workspace_id, id, agent_id, objective, status, "
    "queue_seq, attempts, max_attempts, runs, available_at, created_at, updated_at, "
    "dedupe_key, schedule_id, scheduled_for, trigger_id, source_task_id, chain_root, "
    "chain_depth) "
    "VALUES (?, ?, ?, ?, ?, 'queued', ?, 0, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# Who queued a task, written in the transaction that queued it and as a
# statement of its own: a store that was held at an older schema (the tests
# build their older databases that way) still queues a task, as it did.
_SQL_SET_QUEUED_BY = (
    "UPDATE agent_tasks SET queued_by = ? WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# Who queued a task (ADR-0024, section 9.2): the second account of the
# four-eyes rule, and a line of ``vanthor report``. Only for a database that
# has the column (``QUEUED_BY_VERSION``).
_SQL_QUEUED_BY = (
    "SELECT queued_by FROM agent_tasks WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_TASK_BY_KEY = (
    "SELECT id FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND agent_id = ? AND dedupe_key = ?"
)
# A key whose task was pruned (slice 4) is still taken: the prune writes it
# here in the transaction that removes the task.
_SQL_PRUNED_KEY = (
    "SELECT task_id, pruned_at FROM agent_pruned_keys "
    "WHERE user_id = ? AND workspace_id = ? AND agent_id = ? AND dedupe_key = ?"
)
# The agents that have a task running now. Asked for the agents that run one
# task at a time: their other tasks wait.
_SQL_RUNNING_AGENTS = (
    "SELECT DISTINCT agent_id FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'running'"
)
_SQL_AGENT_IS_RUNNING = (
    "SELECT 1 FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND agent_id = ? AND status = 'running' LIMIT 1"
)
_SQL_CLAIM_TASK = (
    "UPDATE agent_tasks SET status = 'running', attempts = attempts + 1, runs = runs + 1, "
    "lease_token = ?, lease_owner = ?, lease_expires_at = ?, lease_deadline = ?, "
    "started_at = ?, finished_at = NULL, updated_at = ?, "
    # A new run: the word that kept an earlier one from being queued again
    # (``_SQL_MARK_RUNNING``) is not about this one. A person put the task
    # back, and it gets its run.
    "error_code = CASE WHEN error_code IN ('parent_completed', 'tree_cancelled') "
    "THEN '' ELSE error_code END "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'queued'"
)
_SQL_EXTEND_LEASE = (
    "UPDATE agent_tasks SET lease_expires_at = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'running' "
    "AND lease_token = ?"
)
# How a claim ends, whoever ends it: the lease is cleared with the same write
# that says what became of the task.
_SQL_END_CLAIM = (
    "UPDATE agent_tasks SET status = ?, attempts = ?, hand_backs = ?, available_at = ?, "
    "finished_at = ?, execution_id = ?, result = ?, error_code = ?, error_message = ?, "
    "updated_at = ?, "
    "lease_token = '', lease_owner = '', lease_expires_at = NULL, lease_deadline = NULL "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'running'"
)
_SQL_CANCEL_TASK = (
    "UPDATE agent_tasks SET status = 'cancelled', finished_at = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'queued'"
)
_SQL_REQUEUE_TASK = (
    "UPDATE agent_tasks SET status = 'queued', max_attempts = ?, hand_backs = 0, "
    "available_at = ?, finished_at = NULL, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status IN ('failed', 'cancelled')"
)
_SQL_COUNT_TASKS = (
    "SELECT agent_id, status, COUNT(*) FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? GROUP BY agent_id, status"
)

_SQL_RUN_COLUMNS = (
    "task_id, run, agent_id, worker, started_at, finished_at, outcome, counted, execution_id, "
    "error_code, iterations, tool_calls, model_calls, input_tokens, output_tokens, currency, cost"
)
_SQL_INSERT_RUN = (
    "INSERT INTO agent_runs (user_id, workspace_id, task_id, run, agent_id, worker, started_at, "
    "outcome, counted) VALUES (?, ?, ?, ?, ?, ?, ?, 'running', 1)"
)
_SQL_END_RUN = (
    "UPDATE agent_runs SET finished_at = ?, outcome = ?, counted = ?, execution_id = ?, "
    "error_code = ?, iterations = ?, tool_calls = ?, model_calls = ?, input_tokens = ?, "
    "output_tokens = ?, currency = ?, cost = ? "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ? AND run = ? AND outcome = 'running'"
)
# In the order the runs were claimed. Not by ``started_at``: two claims can
# share a timestamp on a coarse clock, and the row order can't tie.
_SQL_LIST_RUNS = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM agent_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND (? IS NULL OR agent_id = ?) "
    "AND (? IS NULL OR task_id = ?) ORDER BY rowid DESC LIMIT ?"
)
# For a look at the whole queue (ADR-0024, section 7). Every column named
# here has been in the two tables since migration 7 created them, so one
# statement serves every readable version. The stamps are text of one width
# (:func:`_stamp`), so they compare as time does.
_SQL_OVERVIEW_TASKS = (
    "SELECT status, COUNT(*), "
    "COALESCE(SUM(available_at <= ?), 0), "
    "COALESCE(SUM(lease_expires_at IS NOT NULL AND lease_expires_at <= ?), 0), "
    "COALESCE(SUM(COALESCE(finished_at, updated_at) >= ?), 0) "
    "FROM agent_tasks WHERE user_id = ? AND workspace_id = ? GROUP BY status"
)
_SQL_LAST_RUN = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM agent_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1"
)
_SQL_OLDEST_RUN = "SELECT MIN(started_at) FROM agent_runs WHERE user_id = ? AND workspace_id = ?"
_SQL_ALL_RUNS = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM agent_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND (? IS NULL OR agent_id = ?) "
    "ORDER BY rowid"
)
# The runs that started at or after a moment, for a trend. ``started_at`` is
# written with one width (:func:`_stamp`), so text compares as time does.
_SQL_RUNS_SINCE = (
    f"SELECT {_SQL_RUN_COLUMNS} FROM agent_runs "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND (? IS NULL OR agent_id = ?) "
    "AND started_at >= ? ORDER BY rowid"
)

# Triggers (slice 3). The columns of a stored trigger, in the order
# :func:`trigger_record` reads them: shared with the trigger store, which is
# the only thing that writes one.
TRIGGER_COLUMNS = (
    "id, source_agent_id, on_status, target_agent_id, objective, status, max_attempts, fired, "
    "skipped, last_fired_at, last_task_id, revision, created_at, updated_at"
)
# The enabled triggers an ending of this agent's task sets off, in a fixed
# order, and never more than a bounded number of them.
_SQL_TRIGGERS_FOR = (
    f"SELECT {TRIGGER_COLUMNS} FROM agent_triggers "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND source_agent_id = ? AND status = 'enabled' "
    "AND on_status IN (?, 'any') ORDER BY id LIMIT ?"
)
_SQL_TASK_OF_TRIGGER = (
    "SELECT id FROM agent_tasks "
    "WHERE user_id = ? AND workspace_id = ? AND trigger_id = ? AND source_task_id = ?"
)
_SQL_COUNT_CHAIN = (
    "SELECT COUNT(*) FROM agent_tasks WHERE user_id = ? AND workspace_id = ? AND chain_root = ?"
)
_SQL_TRIGGER_FIRED = (
    "UPDATE agent_triggers SET fired = fired + 1, last_fired_at = ?, last_task_id = ?, "
    "updated_at = ? WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
_SQL_TRIGGER_SKIPPED = (
    "UPDATE agent_triggers SET skipped = skipped + 1, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    """UTC, always with microseconds: text that sorts the way time does."""
    try:
        return moment.astimezone(UTC).isoformat(timespec="microseconds")
    except (OverflowError, ValueError):
        # 9999-12-31T23:59:59-12:00 is a valid moment that has no UTC form
        # in a four-digit year.
        raise StorageError("a date and time must be expressible in UTC") from None


def _moment(value: object, what: str) -> datetime:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        raise StorageError(f"{what} is not a stored date and time") from None
    if moment.tzinfo is None:
        raise StorageError(f"{what} is not a stored date and time")
    return moment


def _optional_moment(value: object, what: str) -> datetime | None:
    return None if value is None else _moment(value, what)


def _money(amount: Decimal) -> str:
    return format(amount.normalize(), "f") if amount else "0"


def config_hash(document: str) -> str:
    """SHA-256 of an agent's configuration, as the text that is stored."""
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


class SQLiteAgentStore:
    """An :class:`~vanthor.memory.agents.AgentRegistry` and
    :class:`~vanthor.memory.agents.TaskQueue` in one SQLite file.

    Creating the store creates the file (and its directory) if needed and
    brings the schema up to date. It never keeps a connection open.

    ``read_only=True`` is the store of a command that only looks (ADR-0020,
    section 11.7). It creates nothing and migrates nothing: the file is read
    at the schema version it has, from slice 1's on
    (:data:`OLDEST_READABLE_VERSION`). Every method that writes raises
    :class:`~vanthor.core.errors.StorageError`, and so does a read of a
    version this code has no statement for.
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

    # ================================================================ agents
    def get_agent(self, scope: Scope, agent_id: str) -> AgentRecord | None:
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            return _get_agent(connection, scope, agent_id)

    def list_agents(self, scope: Scope) -> tuple[AgentRecord, ...]:
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            rows = connection.execute(
                _SQL_LIST_AGENTS, (scope.user_id, scope.workspace_id)
            ).fetchall()
        return tuple(_agent_record(scope, row) for row in rows)

    def create_agent(
        self, scope: Scope, agent_id: str, config: AgentConfig, *, actor: str, confirmation: str
    ) -> AgentRecord:
        if re.fullmatch(IDENTIFIER_PATTERN, agent_id) is None:
            raise StorageError(
                "an agent ID must be 1 to 64 letters, digits, dots, dashes or underscores, "
                "and start with a letter or a digit"
            )
        document = config.model_dump_json()
        entry = _agent_entry(
            AGENT_CREATED, actor, agent_id, "enabled", config, document, confirmation
        )
        with self._database.transaction(write=True) as connection:
            if _get_agent(connection, scope, agent_id) is not None:
                # An ID is an identity: its history must stay one agent's.
                raise StorageError(
                    f"there already is an agent {agent_id} for {scope}: an agent's ID is "
                    "never reused"
                )
            now = self._clock()
            stamp = now.isoformat()
            connection.execute(
                _SQL_INSERT_AGENT,
                (
                    scope.user_id,
                    scope.workspace_id,
                    agent_id,
                    document,
                    uuid.uuid4().hex,
                    stamp,
                    stamp,
                ),
            )
            append_record(connection, scope, entry, now)
            created = _get_agent(connection, scope, agent_id)
        if created is None:  # pragma: no cover - it was written in this transaction
            raise StorageError(f"agent {agent_id} disappeared while it was being stored")
        return created

    def update_agent(
        self,
        scope: Scope,
        agent_id: str,
        *,
        expected_revision: str,
        config: AgentConfig | None = None,
        status: AgentStatus | None = None,
        actor: str,
        confirmation: str,
    ) -> AgentRecord:
        with self._database.transaction(write=True) as connection:
            existing = _get_agent(connection, scope, agent_id)
            if existing is None:
                raise StorageError(f"there is no agent {agent_id} for {scope}")
            if existing.revision != expected_revision:
                raise StorageError(
                    f"agent {agent_id} was changed by another command in the meantime: "
                    "nothing was written, run the command again"
                )
            new_config = existing.config if config is None else config
            new_status = existing.status if status is None else status
            document = new_config.model_dump_json()
            entry = _agent_entry(
                AGENT_CHANGED, actor, agent_id, new_status, new_config, document, confirmation
            )
            now = self._clock()
            connection.execute(
                _SQL_UPDATE_AGENT,
                (
                    new_status,
                    document,
                    uuid.uuid4().hex,
                    now.isoformat(),
                    scope.user_id,
                    scope.workspace_id,
                    agent_id,
                    expected_revision,
                ),
            )
            append_record(connection, scope, entry, now)
            if readable_version(self._database, connection) >= VERIFY_VERSION:
                _withdraw_checks(
                    connection,
                    scope,
                    agent_id,
                    off=new_status != "enabled",
                    checker=new_config.verify_with,
                    changed=new_config.verify_with != existing.config.verify_with,
                    actor=actor,
                    now=now,
                )
            updated = _get_agent(connection, scope, agent_id)
        if updated is None:  # pragma: no cover - it was written in this transaction
            raise StorageError(f"agent {agent_id} disappeared while it was being stored")
        return updated

    # ================================================================ the queue
    def enqueue(
        self,
        scope: Scope,
        agent_id: str,
        objective: str,
        *,
        actor: str,
        max_attempts: int | None = None,
        available_at: datetime | None = None,
    ) -> TaskRecord:
        return self._enqueue(scope, agent_id, objective, "", actor, max_attempts, available_at).task

    def enqueue_once(
        self,
        scope: Scope,
        agent_id: str,
        objective: str,
        *,
        dedupe_key: str,
        actor: str,
        max_attempts: int | None = None,
        available_at: datetime | None = None,
    ) -> Enqueued:
        if re.fullmatch(DEDUPE_KEY_PATTERN, dedupe_key) is None:
            raise StorageError(
                "a task's key must be 1 to 64 letters, digits or . _ : - and start with a "
                "letter or a digit"
            )
        return self._enqueue(
            scope, agent_id, objective, dedupe_key, actor, max_attempts, available_at
        )

    def _enqueue(
        self,
        scope: Scope,
        agent_id: str,
        objective: str,
        dedupe_key: str,
        actor: str,
        max_attempts: int | None,
        available_at: datetime | None,
    ) -> Enqueued:
        check_objective(objective)
        if max_attempts is not None and not 1 <= max_attempts <= MAX_ATTEMPTS:
            raise StorageError(f"a task may have 1 to {MAX_ATTEMPTS} attempts")
        if available_at is not None and available_at.tzinfo is None:
            raise StorageError("a task's start time needs a time zone")
        with self._database.transaction(write=True) as connection:
            agent = _get_agent(connection, scope, agent_id)
            if agent is None:
                raise StorageError(f"there is no agent {agent_id} for {scope}")
            if dedupe_key:
                # Looked up under the write lock that the insert below is
                # made under: of two callers with one key, the second finds
                # the first one's task here. Nothing is written for it, so
                # there is nothing for the audit log to say.
                row = connection.execute(
                    _SQL_TASK_BY_KEY, (scope.user_id, scope.workspace_id, agent_id, dedupe_key)
                ).fetchone()
                if row is not None:
                    return Enqueued(task=_existing(connection, scope, str(row[0])), created=False)
                pruned = connection.execute(
                    _SQL_PRUNED_KEY, (scope.user_id, scope.workspace_id, agent_id, dedupe_key)
                ).fetchone()
                if pruned is not None:
                    # The task that held the key is gone, and the key is
                    # not free: "one task per key, ever" outlives the task.
                    # There is no task to hand back, so this is its own
                    # kind of answer, which says what happened.
                    raise DedupeKeyPruned(
                        f"agent {agent_id} already had a task with the key {dedupe_key} "
                        f"(task {pruned[0]}, removed by `vanthor agents prune` on "
                        f"{str(pruned[1])[:10]}). A key is never free again: nothing was "
                        "queued. Use another key to queue this as new work",
                        agent_id=agent_id,
                        dedupe_key=dedupe_key,
                        task_id=str(pruned[0]),
                        pruned_at=str(pruned[1]),
                    )
            now = self._clock()
            task_id = insert_task(
                connection,
                scope,
                agent,
                objective,
                now=now,
                actor=actor,
                max_attempts=max_attempts,
                available_at=available_at,
                dedupe_key=dedupe_key,
            )
            return Enqueued(task=_existing(connection, scope, task_id), created=True)

    def get_task(self, scope: Scope, task_id: str) -> TaskRecord | None:
        with self._database.transaction(write=False) as connection:
            return read_task(self._database, connection, scope, task_id)

    def list_tasks(
        self,
        scope: Scope,
        *,
        status: TaskStatus | None = None,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> tuple[TaskRecord, ...]:
        _check_limit(limit)
        values = (scope.user_id, scope.workspace_id, status, status, agent_id, agent_id, limit)
        with self._database.transaction(write=False) as connection:
            version = readable_version(self._database, connection)
            if version == 7:
                rows = connection.execute(_SQL_LIST_TASKS_V7, values).fetchall()
            elif version == 8:
                rows = connection.execute(_SQL_LIST_TASKS_V8, values).fetchall()
            else:
                rows = connection.execute(_SQL_LIST_TASKS, values).fetchall()
        return tuple(_task_record(scope, row) for row in rows)

    def next_due(
        self,
        scope: Scope,
        *,
        agent_id: str | None = None,
        skip_agents: Collection[str] = (),
        skip_tasks: Collection[str] = (),
    ) -> TaskRecord | None:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            # Agents that run one task at a time and have one running: their
            # other tasks are not due until it is over. (This only keeps a
            # worker from looking at them. What keeps two of them from
            # running is the same check in ``claim``, under the write lock.)
            held = {
                str(row[0])
                for row in connection.execute(_SQL_RUNNING_AGENTS, key).fetchall()
                if _one_at_a_time(connection, scope, str(row[0]))
            }
            version = readable_version(self._database, connection)
            moment = _stamp(self._clock())
            if version < DELEGATION_VERSION:
                cursor = connection.execute(
                    _SQL_NEXT_DUE_BEFORE_11,
                    (*key, moment, agent_id, agent_id, *key),
                )
            elif version < WAIT_VERSION:
                cursor = connection.execute(
                    _SQL_NEXT_DUE_OF_11,
                    (*key, moment, agent_id, agent_id, *key, *key, *key),
                )
            else:
                cursor = connection.execute(
                    _SQL_NEXT_DUE,
                    (*key, moment, agent_id, agent_id, *key, *key, moment, *key),
                )

            def startable(task: object, agent: object) -> bool:
                return agent not in skip_agents and agent not in held and task not in skip_tasks

            found: str | None = None
            behind: str | None = None
            for row in cursor:
                if not startable(row[0], row[1]):
                    continue
                if version >= WAIT_VERSION and _queued_work_below(
                    connection, scope, str(row[0]), moment, agent_id, startable
                ):
                    # Its deadline has passed (it would not be here
                    # otherwise) and a task it delegated is queued and could
                    # be started by this very look. That one goes first: a
                    # deadline is for a child that is stuck, not for one
                    # that only stands behind its parent in the queue
                    # (ADR-0021, 15.2). The task is returned again by the
                    # look that finds nothing queued below it to start.
                    behind = behind or str(row[0])
                    continue
                found = str(row[0])
                break
            cursor.close()
            if found is None:
                # Only with rows that point at each other, which no
                # delegation writes: the order is a courtesy, and never the
                # reason a queue stands still.
                found = behind
            if found is None:
                return None
            return read_task(self._database, connection, scope, found)

    def claim(
        self,
        scope: Scope,
        task_id: str,
        *,
        worker: str,
        agent_revision: str,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
    ) -> Claim | None:
        _check_lease(lease_seconds)
        if re.fullmatch(WORKER_PATTERN, worker) is None:
            raise StorageError("a worker's name must be 1 to 64 letters, digits or . _ : -")
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            task = _get_task(connection, scope, task_id)
            if task is None or not task.is_due(now):
                return None
            if (
                readable_version(self._database, connection) >= DELEGATION_VERSION
                and connection.execute(
                    _SQL_OPEN_CHILD, (*key, task_id, _stamp(now), *key)
                ).fetchone()
                is not None
            ):
                # It waits for a task it delegated (ADR-0021), and the
                # deadline for that, if it has one, has not passed.
                return None
            agent = _get_agent(connection, scope, task.agent_id)
            if agent is None or agent.status != "enabled" or agent.revision != agent_revision:
                return None
            if (
                agent.config.one_at_a_time
                and connection.execute(_SQL_AGENT_IS_RUNNING, (*key, agent.id)).fetchone()
                is not None
            ):
                # Decided here, under the write lock, and nowhere else: of
                # two workers that each go for a task of this agent, the
                # second one finds the first one's task running.
                return None
            token = secrets.token_hex(16)
            # A claim can be extended, but never past the end of the longest
            # run its agent may have: a worker that is still extending it
            # then is stuck, not working.
            deadline = now + timedelta(seconds=agent.config.timeout_seconds + LEASE_GRACE_SECONDS)
            expires = min(now + timedelta(seconds=lease_seconds), deadline)
            run = task.runs + 1
            connection.execute(
                _SQL_CLAIM_TASK,
                (
                    token,
                    worker,
                    _stamp(expires),
                    _stamp(deadline),
                    _stamp(now),
                    _stamp(now),
                    *key,
                    task_id,
                ),
            )
            connection.execute(_SQL_INSERT_RUN, (*key, task_id, run, agent.id, worker, _stamp(now)))
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=TASK_CLAIMED,
                    actor=WORKER_ACTOR,
                    data={
                        "task": task_id,
                        "agent": agent.id,
                        "run": run,
                        "attempt": task.attempts + 1,
                        "worker": worker,
                        "config_sha256": config_hash(agent.config.model_dump_json()),
                    },
                ),
                now,
            )
            claimed = _get_task(connection, scope, task_id)
        if claimed is None:  # pragma: no cover - it was written in this transaction
            raise StorageError(f"task {task_id} disappeared while it was being claimed")
        return Claim(task=claimed, agent=agent, lease_token=token, run=run)

    def heartbeat(
        self,
        scope: Scope,
        task_id: str,
        lease_token: str,
        *,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
    ) -> bool:
        _check_lease(lease_seconds)
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            deadline = _held(connection, scope, task_id, lease_token)
            if deadline is None or deadline <= now:
                return False
            expires = min(now + timedelta(seconds=lease_seconds), deadline)
            connection.execute(
                _SQL_EXTEND_LEASE, (_stamp(expires), _stamp(now), *key, task_id, lease_token)
            )
            return True

    def finish(
        self,
        scope: Scope,
        task_id: str,
        lease_token: str,
        outcome: TaskOutcome,
        *,
        retry_delay_seconds: float = DEFAULT_RETRY_DELAY_SECONDS,
    ) -> Finished:
        if not 0 <= retry_delay_seconds <= MAX_RETRY_DELAY_SECONDS:
            raise StorageError("a retry delay must be between 0 seconds and 7 days")
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            task = _get_task(connection, scope, task_id)
            if task is None or _held(connection, scope, task_id, lease_token) is None:
                # Not this worker's any more. Whatever it did, the task's
                # story has gone on without it, and is not rewritten.
                return Finished(accepted=False, task=task)
            completed = outcome.state == COMPLETED
            # Handed back: the run made no model call, and for a reason that
            # passes by itself. Anything else that ended early would end the
            # same way next time, so it is an attempt like any other.
            handed_back = (
                not completed and not outcome.attempted and outcome.error_code in HAND_BACK_CODES
            )
            counted = not handed_back
            attempts = task.attempts if counted else task.attempts - 1
            hand_backs = task.hand_backs + (1 if handed_back else 0)
            error_code, error_message = outcome.error_code, outcome.error_message
            delay = retry_delay_seconds
            version = readable_version(self._database, connection)
            # Written on the row while it ran: a walk down its tree found it
            # running and could not stop it.
            mark = task.error_code if task.error_code in ORPHAN_REASONS else ""
            status: TaskStatus
            # A run that delegated (ADR-0021) and completed has not answered
            # its task: it asked someone else. The runtime can't suspend a
            # run, so the run is over and the task is not. It goes back to
            # the queue, is not due while a child of it is unfinished, and
            # its next run is shown what the children answered. The attempt
            # is given back: nothing failed. How often this can happen is
            # bounded where a delegation is made (MAX_DELEGATIONS_PER_TASK).
            delegated = 0
            if completed and version >= VERIFY_VERSION:
                (delegated,) = connection.execute(
                    _SQL_DELEGATED_BY_RUN, (*key, task_id, task.runs)
                ).fetchone()
            elif completed and version >= DELEGATION_VERSION:
                (delegated,) = connection.execute(
                    _SQL_DELEGATED_BY_RUN_OF_12, (*key, task_id, task.runs)
                ).fetchone()
            delegated = int(delegated)
            if delegated:
                status, error_code, error_message = "queued", "", ""
                attempts, delay = task.attempts - 1, 0.0
                # The attempt is given back, and the run's row and the audit
                # record say so: ``counted`` means "used up an attempt".
                counted = False
            elif completed:
                status, error_code, error_message = "completed", "", ""
            elif handed_back and hand_backs >= MAX_HAND_BACKS:
                # Bounded: a task nobody can start is not claimed forever.
                status = "failed"
                error_message = (
                    f"the task was handed back {hand_backs} times before a first model call "
                    f"(the last time: {outcome.error_code}) and is not tried again by itself"
                )
                error_code = HANDED_BACK_TOO_OFTEN
            elif attempts < task.max_attempts and not outcome.final:
                status = "queued"
                # Backoff. Twice as long after every hand-back: whatever kept
                # the run from starting is given more time each time. And
                # twice as long after every attempt that failed, for the
                # same reason: a provider that is down is not helped by
                # being asked again at once, or at a steady beat.
                delay = backoff_seconds(delay, hand_backs if handed_back else attempts)
            else:
                status = "failed"
            # A run that did not complete and left a tool call behind whose
            # outcome nobody knows is not followed by another attempt
            # (ADR-0031): the next one would do the same work, and the tool
            # may already have done its part of it. Read from the recorded
            # calls of this run, in this write, not from what the worker
            # says. A run that delegated and completed is not an attempt
            # that failed: its task goes on, and its next run is refused
            # that tool instead (the worker tells it so).
            unresolved = (
                _unresolved_effects(connection, scope, task_id, task.runs)
                if status == "queued" and not delegated and version >= EFFECTS_VERSION
                else []
            )
            if unresolved:
                status, error_code = "failed", EFFECT_UNKNOWN
                error_message = _effect_message(unresolved)
            # A delegated task that would go back to the queue for nobody is
            # cancelled instead, in this write (ADR-0021, "Review fixes
            # (slice 2)"): another run of it would be work, and perhaps more
            # delegations, that no task will ever read.
            orphaned = (
                (mark or _nobody_waits(connection, scope, task_id, now))
                if status == "queued" and version >= WAIT_VERSION
                else ""
            )
            if orphaned:
                status = "cancelled"
                error_code, error_message = orphaned, _ORPHAN_MESSAGES[orphaned]
            available = now + timedelta(seconds=delay) if status == "queued" else task.available_at
            connection.execute(
                _SQL_END_CLAIM,
                (
                    status,
                    attempts,
                    hand_backs,
                    _stamp(available),
                    None if status == "queued" else _stamp(now),
                    outcome.execution_id,
                    # What a run said when it delegated is not its task's
                    # answer, and is not kept as one.
                    outcome.result if completed and not delegated else None,
                    error_code,
                    error_message,
                    _stamp(now),
                    *key,
                    task_id,
                ),
            )
            connection.execute(
                _SQL_END_RUN,
                (
                    _stamp(now),
                    outcome.state,
                    1 if counted else 0,
                    outcome.execution_id,
                    "" if completed else outcome.error_code,
                    outcome.iterations,
                    outcome.tool_calls,
                    outcome.model_calls,
                    outcome.input_tokens,
                    outcome.output_tokens,
                    outcome.currency,
                    None if outcome.cost is None else _money(outcome.cost),
                    *key,
                    task_id,
                    task.runs,
                ),
            )
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=TASK_FINISHED,
                    actor=WORKER_ACTOR,
                    execution_id=outcome.execution_id,
                    data={
                        "task": task_id,
                        "agent": task.agent_id,
                        "run": task.runs,
                        "state": outcome.state,
                        "counted": counted,
                        "status": status,
                        **({"delegated": delegated} if delegated else {}),
                        **({"because": orphaned} if orphaned else {}),
                        # Why a task with attempts left is not tried again:
                        # how many of the run's tool calls have no known
                        # outcome. The calls are in `agents task`.
                        **({"effects_unknown": len(unresolved)} if unresolved else {}),
                    },
                ),
                now,
            )
            abandoned, left_running = _end_below(
                connection, scope, task, status, mark, orphaned, now, version
            )
            # Verification (ADR-0021, section 17), in this same write. A
            # check that completed: the harness reads its verdict. Delegated
            # work that completed: the harness queues its check, if the
            # agent that asked for the work names a verifier. Each is a step
            # of its own: the ending is recorded whatever becomes of it.
            link = (
                connection.execute(_SQL_LINK, (*key, task_id)).fetchone()
                if version >= VERIFY_VERSION
                else None
            )
            is_check = link is not None and bool(link[8])
            checked = _Checked()
            if link is not None and status == "completed":
                checked = (
                    _record_verdict(self._database, connection, scope, task, link, outcome, now)
                    if is_check
                    else queue_verification(
                        self._database, connection, scope, task, link, now, marked=bool(mark)
                    )
                )
            # Shared context (section 18), in this same write and a step of
            # its own. Delegated work that completed: its answer is stored
            # as a proposal for a person, if the agent that asked for the
            # work is stored that way. A check is never proposed: it is the
            # harness's question, and its answer is a verdict.
            proposed = _Proposed()
            if (
                link is not None
                and status == "completed"
                and not is_check
                and version >= PROPOSAL_VERSION
            ):
                proposed = propose_answer(
                    self._database, connection, scope, task, link, outcome, now, marked=bool(mark)
                )
            ended = _get_task(connection, scope, task_id)
            # A task that failed because it was handed back too often never
            # ran: every start ended before a first model call (the stop
            # file, a budget with no room). A `failed` trigger is about work
            # that was tried and went wrong, and its follow-up would be
            # queued into the same stop or the same empty budget. So nothing
            # fires, and nothing is recorded as skipped: no trigger was due.
            # A person who retries the task gets its triggers when that run
            # ends.
            never_ran = status == "failed" and error_code == HANDED_BACK_TOO_OFTEN
            # The ending and what it sets off are one write: a follow-up
            # can't exist without the ending it follows, or the other way.
            # A check sets off no trigger either, however it ends: it is the
            # harness's bookkeeping about another task's answer, not work
            # its agent was given, and a verdict must cause nothing. The
            # same for a run the worker reports as a check of another kind
            # (``TaskOutcome.checking``: the review of an assignment's
            # change set, ADR-0022, section 18).
            fired, notices = (
                ((), ())
                if never_ran or is_check or outcome.checking
                else fire_triggers(self._database, connection, scope, ended, now)
            )
            return Finished(
                accepted=True,
                task=ended,
                handed_back=handed_back,
                delegated=delegated,
                abandoned=abandoned,
                left_running=left_running,
                orphaned=orphaned,
                fired=fired,
                trigger_notices=notices,
                verification_task=checked.task_id,
                verification_agent=checked.agent_id,
                verification_skipped=checked.skipped,
                verification_note=checked.note,
                verdict=checked.verdict,
                verdict_parsed=checked.parsed,
                proposal=proposed.proposal_id,
                proposal_skipped=proposed.skipped,
                proposal_note=proposed.note,
            )

    def recover_expired(self, scope: Scope) -> tuple[Recovered, ...]:
        key = (scope.user_id, scope.workspace_id)
        recovered: list[Recovered] = []
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            rows = connection.execute(_SQL_EXPIRED_TASKS, (*key, _stamp(now))).fetchall()
            for (task_id,) in rows:
                task = _get_task(connection, scope, str(task_id))
                if task is None:  # pragma: no cover - selected in this transaction
                    continue
                version = readable_version(self._database, connection)
                # As in ``finish``: a run that left a tool call behind whose
                # outcome nobody knows is not followed by another attempt
                # (ADR-0031). A worker that died inside a call left its row
                # open, which is exactly that.
                unresolved = (
                    _unresolved_effects(connection, scope, task.id, task.runs)
                    if task.attempts < task.max_attempts and version >= EFFECTS_VERSION
                    else []
                )
                requeue = task.attempts < task.max_attempts and not unresolved
                status: TaskStatus = "queued" if requeue else "failed"
                mark = task.error_code if task.error_code in ORPHAN_REASONS else ""
                # As in ``finish``: not back to the queue for nobody.
                orphaned = (
                    (mark or _nobody_waits(connection, scope, task.id, now))
                    if requeue and version >= WAIT_VERSION
                    else ""
                )
                if orphaned:
                    requeue, status = False, "cancelled"
                connection.execute(
                    _SQL_END_CLAIM,
                    (
                        status,
                        # Counted: nobody can say how far the run got.
                        task.attempts,
                        task.hand_backs,
                        _stamp(now) if requeue else _stamp(task.available_at),
                        None if requeue else _stamp(now),
                        "",
                        None,
                        orphaned or (EFFECT_UNKNOWN if unresolved else LEASE_EXPIRED),
                        "the worker that held this task stopped reporting before the run "
                        "ended. What the run did before that is not known"
                        + (f". And {_ORPHAN_MESSAGES[orphaned]}" if orphaned else "")
                        + (f". And {_effect_message(unresolved)}" if unresolved else ""),
                        _stamp(now),
                        *key,
                        task.id,
                    ),
                )
                connection.execute(
                    _SQL_END_RUN,
                    (
                        _stamp(now),
                        ABANDONED,
                        1,
                        "",
                        LEASE_EXPIRED,
                        0,
                        0,
                        0,
                        0,
                        0,
                        "",
                        None,
                        *key,
                        task.id,
                        task.runs,
                    ),
                )
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=TASK_LEASE_EXPIRED,
                        actor=WORKER_ACTOR,
                        data={
                            "task": task.id,
                            "agent": task.agent_id,
                            "run": task.runs,
                            "worker": task.lease_owner,
                            "status": status,
                            **({"because": orphaned} if orphaned else {}),
                            **({"effects_unknown": len(unresolved)} if unresolved else {}),
                        },
                    ),
                    now,
                )
                abandoned, left_running = _end_below(
                    connection, scope, task, status, mark, orphaned, now, version
                )
                after = _get_task(connection, scope, task.id)
                if after is not None:
                    # A task that failed here has ended like any other. A
                    # check sets off nothing, as in ``finish``.
                    fired, notices = (
                        ((), ())
                        if version >= VERIFY_VERSION
                        and (found := connection.execute(_SQL_LINK, (*key, task.id)).fetchone())
                        is not None
                        and found[8]
                        else fire_triggers(self._database, connection, scope, after, now)
                    )
                    recovered.append(
                        Recovered(
                            task=after,
                            worker=task.lease_owner,
                            requeued=requeue,
                            orphaned=orphaned,
                            abandoned=abandoned,
                            left_running=left_running,
                            fired=fired,
                            trigger_notices=notices,
                        )
                    )
        return tuple(recovered)

    def cancel_task(self, scope: Scope, task_id: str, *, actor: str) -> TaskRecord:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            task = _existing(connection, scope, task_id)
            if task.status != "queued":
                hint = (
                    ": it is running. `vanthor stop` ends every run before its next step"
                    if task.status == "running"
                    else ""
                )
                raise StorageError(
                    f"task {task_id} is {task.status}, and only a queued task can be "
                    f"cancelled{hint}"
                )
            connection.execute(_SQL_CANCEL_TASK, (_stamp(now), _stamp(now), *key, task_id))
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=TASK_CANCELLED, actor=actor, data={"task": task_id, "agent": task.agent_id}
                ),
                now,
            )
            return _existing(connection, scope, task_id)

    def cancel_tree(self, scope: Scope, task_id: str, *, actor: str) -> TreeCancelled:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            task = _existing(connection, scope, task_id)
            if task.status == "running":
                raise StorageError(
                    f"task {task_id} is running, and a running task can't be cancelled. "
                    "`vanthor stop` ends every run before its next step. Nothing below it "
                    "was cancelled either: its run may be about to use it"
                )
            cancelled: list[str] = []
            if task.status == "queued":
                connection.execute(_SQL_CANCEL_TASK, (_stamp(now), _stamp(now), *key, task_id))
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=TASK_CANCELLED,
                        actor=actor,
                        data={"task": task_id, "agent": task.agent_id, "tree": True},
                    ),
                    now,
                )
                cancelled.append(task_id)
            below, running = cancel_queued_below(
                connection, scope, task_id, now=now, actor=actor, because=TREE_CANCELLED
            )
            return TreeCancelled(
                task=_existing(connection, scope, task_id),
                cancelled=(*cancelled, *below),
                running=running,
            )

    def retry_task(
        self,
        scope: Scope,
        task_id: str,
        *,
        actor: str,
        effects_reviewed: bool = False,
        confirmation: str = "",
    ) -> TaskRecord:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            task = _existing(connection, scope, task_id)
            if task.status not in {"failed", "cancelled"}:
                raise StorageError(
                    f"task {task_id} is {task.status}: only a failed or cancelled task can be "
                    "put back in the queue"
                )
            # Tool calls of the task, in any of its runs, whose outcome
            # nobody knows (ADR-0031). Another run would be told of them and
            # may call the same tools: that is a person's decision, said in
            # so many words, and recorded with who said it.
            unresolved = (
                _unresolved_effects(connection, scope, task_id, None)
                if readable_version(self._database, connection) >= EFFECTS_VERSION
                else []
            )
            if unresolved and not effects_reviewed:
                raise EffectsUnreviewed(
                    f"task {task_id} is not put back in the queue: {_effect_message(unresolved)}"
                )
            if unresolved:
                connection.execute(_SQL_REVIEW_EFFECTS, (_stamp(now), actor, *key, task_id))
            allowed = max(task.max_attempts, task.attempts + 1)
            # A task that was cancelled before its time still waits for it.
            connection.execute(
                _SQL_REQUEUE_TASK,
                (allowed, _stamp(max(now, task.available_at)), _stamp(now), *key, task_id),
            )
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=TASK_REQUEUED,
                    actor=actor,
                    data={
                        "task": task_id,
                        "agent": task.agent_id,
                        "max_attempts": allowed,
                        # A person said they had looked at this many tool
                        # calls with an unknown outcome, and how they said it.
                        **(
                            {"effects_reviewed": len(unresolved), "confirmation": confirmation}
                            if unresolved
                            else {}
                        ),
                    },
                ),
                now,
            )
            return _existing(connection, scope, task_id)

    # ================================================================ history
    def list_runs(
        self,
        scope: Scope,
        *,
        agent_id: str | None = None,
        task_id: str | None = None,
        limit: int = 50,
    ) -> tuple[RunRecord, ...]:
        _check_limit(limit)
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            rows = connection.execute(
                _SQL_LIST_RUNS,
                (scope.user_id, scope.workspace_id, agent_id, agent_id, task_id, task_id, limit),
            ).fetchall()
        return tuple(_run_record(row) for row in rows)

    def metrics(self, scope: Scope, *, agent_id: str | None = None) -> tuple[AgentMetrics, ...]:
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            agents = [
                str(row[0])
                for row in connection.execute(_SQL_LIST_AGENTS, key).fetchall()
                if agent_id is None or row[0] == agent_id
            ]
            counts = connection.execute(_SQL_COUNT_TASKS, key).fetchall()
            rows = connection.execute(_SQL_ALL_RUNS, (*key, agent_id, agent_id)).fetchall()
        runs = [_run_record(row) for row in rows]
        return tuple(
            _metrics(
                name,
                {str(status): int(count) for agent, status, count in counts if agent == name},
                [run for run in runs if run.agent_id == name],
            )
            for name in agents
        )

    def overview(self, scope: Scope, *, now: datetime | None = None) -> QueueOverview:
        """The queue as counts, and the run that started last: what
        ``vanthor status`` shows. Reads only, and decides nothing. ``now``
        is the moment the caller's whole screen is drawn for."""
        key = (scope.user_id, scope.workspace_id)
        now = self._clock() if now is None else now
        moment = _stamp(now)
        today = _stamp(now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0))
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            counted = connection.execute(
                _SQL_OVERVIEW_TASKS, (moment, moment, today, *key)
            ).fetchall()
            last = connection.execute(_SQL_LAST_RUN, key).fetchone()
            (oldest,) = connection.execute(_SQL_OLDEST_RUN, key).fetchone()
        by_status = {str(row[0]): tuple(int(value) for value in row[1:]) for row in counted}
        return QueueOverview(
            tasks=tuple(
                (status, by_status[status][0]) for status in TASK_STATUSES if status in by_status
            ),
            due=by_status.get("queued", (0, 0, 0, 0))[1],
            lease_expired=by_status.get("running", (0, 0, 0, 0))[2],
            failed_today=by_status.get("failed", (0, 0, 0, 0))[3],
            last_run=None if last is None else _run_record(last),
            oldest_run_at=_optional_moment(oldest, "the start of the oldest stored run"),
        )

    def trends(
        self,
        scope: Scope,
        *,
        by: TrendBy,
        periods: int = DEFAULT_TREND_PERIODS,
        agent_id: str | None = None,
    ) -> tuple[AgentTrend, ...]:
        if not 1 <= periods <= MAX_TREND_PERIODS:
            raise StorageError(f"a trend has 1 to {MAX_TREND_PERIODS} periods")
        key = (scope.user_id, scope.workspace_id)
        starts = period_starts(self._clock(), by, periods)
        with self._database.transaction(write=False) as connection:
            readable_version(self._database, connection)
            agents = [
                str(row[0])
                for row in connection.execute(_SQL_LIST_AGENTS, key).fetchall()
                if agent_id is None or row[0] == agent_id
            ]
            rows = connection.execute(
                _SQL_RUNS_SINCE, (*key, agent_id, agent_id, _stamp(starts[0]))
            ).fetchall()
        runs = [_run_record(row) for row in rows]
        return tuple(
            AgentTrend(
                agent_id=name,
                by=by,
                periods=tuple(
                    TrendPeriod(
                        key=f"{start:%Y-%m-%d}",
                        start=start,
                        # The same arithmetic as the totals, over the runs
                        # that started in this period. A run that started
                        # before the period's end and ended after it is in
                        # the period it started in.
                        metrics=_metrics(
                            name,
                            {},
                            [
                                run
                                for run in runs
                                if run.agent_id == name
                                and bucket_start(run.started_at, by) == start
                            ],
                        ),
                    )
                    for start in starts
                ),
            )
            for name in agents
        )


def has_agent_tables(path: Path) -> bool:
    """Whether the database at ``path`` exists and has the agents' tables.
    Changes nothing, and can't: the file is opened for reading only (ADR-0024,
    decision 63). A reader treats a missing or older database as empty."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="agent database", read_only=True)
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("agent_tasks",)).fetchone() is not None


def readable_version(database: SQLiteDatabase, connection: Connection) -> int:
    """The schema version a look reads ``connection``'s database at.

    A store that brought its database up to date reads the latest, and is
    not asked twice. One that only looks (``read_only``) reads the file as
    it is: this returns the version it has, and raises
    :class:`~vanthor.core.errors.StorageError` for one this code has no
    statements for. Asked inside the transaction that reads, so that a
    migration by another process can't come between the question and the
    read.
    """
    if not database.read_only:
        return LATEST_VERSION
    version = schema_version(connection)
    if version > LATEST_VERSION:
        raise StorageError(
            f"the agent database at {database.path} has schema version {version}, and this "
            f"VANTHOR only knows versions up to {LATEST_VERSION}: upgrade VANTHOR to use it"
        )
    if version not in READABLE_VERSIONS:
        # No statement here was written for this version. Guessing which
        # columns it has is how a reader shows wrong rows, so it says what
        # brings the file up to date instead.
        raise StorageError(
            f"the agent database at {database.path} has schema version {version}, which this "
            "VANTHOR can't read without bringing it up to date. A command that changes "
            "something does that, for example `vanthor agents run-due`"
        )
    return version


def read_task(
    database: SQLiteDatabase, connection: Connection, scope: Scope, task_id: str
) -> TaskRecord | None:
    """One task, for a look: read at the schema version the database has."""
    version = readable_version(database, connection)
    key = (scope.user_id, scope.workspace_id, task_id)
    if version == 7:
        row = connection.execute(_SQL_GET_TASK_V7, key).fetchone()
    elif version == 8:
        row = connection.execute(_SQL_GET_TASK_V8, key).fetchone()
    else:
        row = connection.execute(_SQL_GET_TASK, key).fetchone()
    return None if row is None else _task_record(scope, row)


# ---------------------------------------------------------------- shared with the schedules
def cancel_queued_below(
    connection: Connection,
    scope: Scope,
    task_id: str,
    *,
    now: datetime,
    actor: str,
    because: str,
    through_finished: bool = True,
    past_deadline_only: bool = False,
    untouched_since: datetime | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Cancel the queued tasks below ``task_id`` in its delegation tree,
    each with its audit record, in the caller's write transaction. Returns
    the tasks cancelled and the tasks found running, as IDs.

    A queued task is cancelled, and the walk goes on below it. A task that
    is **running** can't be stopped from here. It is marked instead
    (``_SQL_MARK_RUNNING``): when its run ends it is not queued again, and
    what is queued below it is cancelled then, in that write. Until then
    nothing below it is touched: its run may be about to read it.

    Three switches make the walk as narrow as who asked for it:

    * ``through_finished``: whether to go on below a task that is over
      (completed, failed, cancelled). A person who cancels a tree means all
      of it. A task that completes means only what *it* stopped waiting
      for: what is queued below a child that failed is decision 12's, and
      is left as it was.
    * ``past_deadline_only``: directly below ``task_id``, only the tasks
      whose stored deadline (``wait_until``) has passed. A task that was
      delegated without one is never abandoned by this walk.
    * ``untouched_since``: only queued tasks nobody wrote to since that
      moment. A task a person put back in the queue after that is the
      person's, and is left alone with everything below it.

    A cancelled task sets off no trigger, as one a person cancels sets off
    none: a trigger is about work that ended, and this work was not done.

    Bounded by rows, not by trust in them: each task is visited once, and
    no more than ``_MAX_TREE_WALK`` in all.
    """
    key = (scope.user_id, scope.workspace_id)
    cancelled: list[str] = []
    running: list[str] = []
    seen = {task_id}
    pending = [task_id]
    moment = _stamp(now)
    while pending and len(seen) <= _MAX_TREE_WALK:
        parent = pending.pop(0)
        rows = connection.execute(_SQL_CHILD_IDS, (*key, parent, _MAX_TREE_WALK)).fetchall()
        for found, wait_until in rows:
            child = str(found)
            if child in seen:
                continue
            seen.add(child)
            if (
                past_deadline_only
                and parent == task_id
                and (wait_until is None or str(wait_until) > moment)
            ):
                continue
            facts = connection.execute(_SQL_TASK_STATUS, (*key, child)).fetchone()
            state = None if facts is None else facts[0]
            if state == "running":
                connection.execute(_SQL_MARK_RUNNING, (because, moment, *key, child))
                running.append(child)
                continue
            if facts is not None and state == "queued":
                if untouched_since is not None and str(facts[2]) >= _stamp(untouched_since):
                    continue
                connection.execute(_SQL_CANCEL_TASK, (moment, moment, *key, child))
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=TASK_CANCELLED,
                        actor=actor,
                        data={
                            "task": child,
                            "agent": str(facts[1]),
                            "because": because,
                            "above": task_id,
                        },
                    ),
                    now,
                )
                cancelled.append(child)
            elif not through_finished:
                continue
            pending.append(child)
    return tuple(cancelled), tuple(running)


def _nobody_waits(connection: Connection, scope: Scope, task_id: str, now: datetime) -> str:
    """Why a delegated task that would go back to the queue has nobody to
    answer to, or ``""``: the task that delegated it has completed, and the
    deadline it was delegated with has passed. Without a deadline nothing is
    decided here: a task delegated by an agent that waits without limit is
    queued again as it always was.
    """
    key = (scope.user_id, scope.workspace_id)
    row = connection.execute(_SQL_DELEGATED_FROM, (*key, task_id)).fetchone()
    if row is None or row[1] is None or str(row[1]) > _stamp(now):
        return ""
    parent = connection.execute(_SQL_TASK_STATUS, (*key, str(row[0]))).fetchone()
    return PARENT_COMPLETED if parent is not None and parent[0] == "completed" else ""


def _end_below(
    connection: Connection,
    scope: Scope,
    task: TaskRecord,
    status: str,
    mark: str,
    orphaned: str,
    now: datetime,
    version: int,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What the end of ``task``'s run cancels below it, in the same write:
    the tasks cancelled and the tasks found running (and marked).

    * The task was cancelled instead of queued again (``orphaned``): it gets
      its own ``task.cancelled`` record, which says why, and what it
      delegated goes with it.
    * A person cancelled its tree while it ran (``mark``) and it ended some
      other way: what is queued below it is cancelled now, as it would have
      been then.
    * It completed: the tasks it stopped waiting for, and only those. See
      :func:`cancel_queued_below` for how narrow that is.
    """
    if version < DELEGATION_VERSION:
        return (), ()
    key = (scope.user_id, scope.workspace_id)
    if orphaned:
        above = connection.execute(_SQL_DELEGATED_FROM, (*key, task.id)).fetchone()
        append_record(
            connection,
            scope,
            AuditEntry(
                type=TASK_CANCELLED,
                actor=WORKER_ACTOR,
                data={
                    "task": task.id,
                    "agent": task.agent_id,
                    "because": orphaned,
                    **({} if above is None else {"above": str(above[0])}),
                    "run": task.runs,
                },
            ),
            now,
        )
    reason = orphaned or (mark if mark == TREE_CANCELLED else "")
    if reason:
        return cancel_queued_below(
            connection,
            scope,
            task.id,
            now=now,
            actor=WORKER_ACTOR,
            because=reason,
            through_finished=reason == TREE_CANCELLED,
        )
    if status == "completed" and version >= WAIT_VERSION:
        return cancel_queued_below(
            connection,
            scope,
            task.id,
            now=now,
            actor=WORKER_ACTOR,
            because=PARENT_COMPLETED,
            through_finished=False,
            past_deadline_only=True,
            untouched_since=task.started_at or now,
        )
    return (), ()


def _queued_work_below(
    connection: Connection,
    scope: Scope,
    task_id: str,
    moment: str,
    agent_id: str | None,
    startable: Callable[[object, object], bool],
) -> bool:
    """Whether a queued task below ``task_id`` could be started by the look
    that asks: it is due, its agent is enabled and is one the look serves,
    and it does not wait for a task of its own. A queued task that can't be
    started is looked below (it may wait for one that can). A running or
    finished one is not: what is below it is its own business.
    """
    key = (scope.user_id, scope.workspace_id)
    seen = {task_id}
    pending = [task_id]
    while pending and len(seen) <= _MAX_TREE_WALK:
        parent = pending.pop(0)
        rows = connection.execute(
            _SQL_QUEUED_CHILDREN, (*key, *key, parent, _MAX_TREE_WALK)
        ).fetchall()
        for found, agent, available_at in rows:
            child = str(found)
            if child in seen:
                continue
            seen.add(child)
            pending.append(child)
            if (
                str(available_at) > moment
                or (agent_id is not None and agent != agent_id)
                or not startable(child, agent)
            ):
                continue
            record = _get_agent(connection, scope, str(agent))
            if record is None or record.status != "enabled":
                continue
            if connection.execute(_SQL_OPEN_CHILD, (*key, child, moment, *key)).fetchone() is None:
                return True
    return False


def backoff_seconds(base: float, times: int) -> float:
    """How long to wait after the ``times``-th failure in a row: ``base``,
    then twice as long each time, and never more than a week.

    No random part (jitter). Jitter keeps many clients from retrying in
    step against one server. Here one worker runs one task at a time, and a
    wait that can be computed by hand is worth more than one that can't.
    """
    return min(base * (1 << min(max(times - 1, 0), 32)), MAX_RETRY_DELAY_SECONDS)


def check_objective(objective: str) -> None:
    if not objective.strip():
        raise StorageError("a task needs an objective")
    if len(objective) > MAX_OBJECTIVE_CHARS:
        raise StorageError(f"an objective must fit in {MAX_OBJECTIVE_CHARS} characters")


def insert_task(
    connection: Connection,
    scope: Scope,
    agent: AgentRecord,
    objective: str,
    *,
    now: datetime,
    actor: str,
    max_attempts: int | None = None,
    available_at: datetime | None = None,
    dedupe_key: str = "",
    schedule_id: str = "",
    scheduled_for: datetime | None = None,
    missed: int = 0,
    trigger_id: str = "",
    source: TaskRecord | None = None,
    delegation: Mapping[str, object] | None = None,
    delegated_by: TaskRecord | None = None,
) -> str:
    """Add a queued task and its audit record, inside the caller's write
    transaction. The one place a task row is created, whoever queues it: a
    person (``enqueue``), a schedule's firing or a trigger. Returns the
    task's ID.

    ``source`` is the task whose ending a trigger answers. The new task is
    one deeper in that task's chain, and the chain's first task is carried
    on: both are worked out here, from the stored row, so no caller can
    hand in a depth of its own.

    ``delegation`` is what the audit record of a delegated task says about
    where it came from (ADR-0021). The store that delegates works it out,
    under the same write lock, and writes the delegation's own row.

    ``delegated_by`` is the task whose run delegated the new one. The new
    task is part of that task's chain: it carries the same first task and
    the same depth (a delegation is not a follow-up, so it is not deeper).
    So the tasks a trigger queues and the tasks a run delegates are counted
    in one chain, and neither starts the other's bounds afresh."""
    key = (scope.user_id, scope.workspace_id)
    task_id = f"tsk_{uuid.uuid4().hex[:16]}"
    attempts = agent.config.max_attempts if max_attempts is None else max_attempts
    chained = bool(trigger_id) and source is not None
    root = (source.chain_root or source.id) if chained and source is not None else ""
    depth = source.chain_depth + 1 if chained and source is not None else 0
    if delegated_by is not None and not chained:
        root = delegated_by.chain_root or delegated_by.id
        depth = delegated_by.chain_depth
    (sequence,) = connection.execute(_SQL_NEXT_QUEUE_SEQ, key).fetchone()
    connection.execute(
        _SQL_INSERT_TASK,
        (
            *key,
            task_id,
            agent.id,
            objective,
            sequence,
            attempts,
            _stamp(now if available_at is None else available_at),
            _stamp(now),
            _stamp(now),
            dedupe_key,
            schedule_id,
            None if scheduled_for is None else _stamp(scheduled_for),
            trigger_id if chained else "",
            source.id if chained and source is not None else "",
            root,
            depth,
        ),
    )
    if schema_version(connection) >= QUEUED_BY_VERSION:
        # Who queued it, as the audit record below names them: a person's
        # account, a schedule, a trigger, a delegation.
        connection.execute(_SQL_SET_QUEUED_BY, (actor, *key, task_id))
    # The task and the agent, never the objective: the log is forever, and a
    # task's text is its owner's to delete one day.
    data: dict[str, object] = {"task": task_id, "agent": agent.id, "max_attempts": attempts}
    if dedupe_key:
        data["key"] = dedupe_key
    if schedule_id and scheduled_for is not None:
        data |= {
            "schedule": schedule_id,
            "scheduled_for": _stamp(scheduled_for),
            "missed": missed,
        }
    if chained and source is not None:
        data |= {"trigger": trigger_id, "source_task": source.id, "depth": depth}
    if delegation:
        data |= delegation
    append_record(connection, scope, AuditEntry(type=TASK_ENQUEUED, actor=actor, data=data), now)
    return task_id


def chain_count(connection: Connection, scope: Scope, root: str) -> int:
    """How many tasks the chain that began with task ``root`` holds beside
    it, inside the caller's transaction. What every way of queueing a task
    for another compares with ``MAX_CHAIN_TASKS``."""
    row = connection.execute(_SQL_COUNT_CHAIN, (scope.user_id, scope.workspace_id, root)).fetchone()
    return int(row[0])


def cancel_queued_task(
    connection: Connection,
    scope: Scope,
    task_id: str,
    *,
    agent_id: str,
    actor: str,
    because: str,
    now: datetime,
) -> bool:
    """Cancel a task that is still queued, with its ``task.cancelled``
    record, inside the caller's write transaction. False, and nothing
    written, for a task in any other state. For a check the harness queued
    and that has nobody left to run it: ``because`` is one fixed word."""
    moment = _stamp(now)
    done = connection.execute(
        _SQL_CANCEL_TASK, (moment, moment, scope.user_id, scope.workspace_id, task_id)
    ).rowcount
    if done != 1:
        return False
    append_record(
        connection,
        scope,
        AuditEntry(
            type=TASK_CANCELLED,
            actor=actor,
            data={"task": task_id, "agent": agent_id, "because": because},
        ),
        now,
    )
    return True


# ---------------------------------------------------------------- verification
class _Checked:
    """What the end of a task did about verification, for ``Finished``."""

    def __init__(
        self,
        *,
        task_id: str = "",
        agent_id: str = "",
        skipped: str = "",
        note: str = "",
        verdict: str = "",
        parsed: bool = True,
    ) -> None:
        self.task_id, self.agent_id = task_id, agent_id
        self.skipped, self.note = skipped, note
        self.verdict, self.parsed = verdict, parsed


def queue_verification(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    child: TaskRecord,
    link: tuple[object, ...],
    now: datetime,
    *,
    marked: bool = False,
) -> _Checked:
    """Queue the check of ``child``'s answer, inside the write transaction
    that completed it (ADR-0021, section 17). ``link`` is the child's
    delegation row (``_SQL_LINK``).

    Nothing a model said decides any of this. Whether there is a check is
    the stored configuration of the agent that asked for the work, read
    now (``verify_with``). Who checks is the agent named there, and it is
    refused when it is not independent of the work: the agent that did it,
    the agent that asked, or an agent above in the tree. What the check may
    do is the work's own stored ceiling with every tool taken out. It hangs
    under the task that waits for the work, with the work's deadline, in the
    work's tree and chain, against the work's payer.

    A check that is due and is not queued leaves a ``verification.skipped``
    record with the reason. The step is a savepoint: whatever goes wrong in
    it is undone and reported, and the child's ending stays recorded.
    """
    key = (scope.user_id, scope.workspace_id)
    parent_id, asking_id = str(link[0]), str(link[1])
    name: str | None = None
    try:
        with database.step(connection):
            asking = _get_agent(connection, scope, asking_id)
            name = None if asking is None else asking.config.verify_with
            if asking is None or name is None:
                return _Checked()
            if connection.execute(_SQL_CHECK_OF, (*key, child.id)).fetchone() is not None:
                # It has its check: a task completes once, and this is only
                # for rows somebody edited.
                return _Checked()
            verifier = _get_agent(connection, scope, name)
            parent = _get_task(connection, scope, parent_id)
            root, payer = str(link[3]), str(link[5])
            deadline = None if link[7] is None else str(link[7])
            # The agents this work was done for, nearest first: none of
            # them may judge it, and neither may the one that did it.
            involved = {child.agent_id, asking_id, payer}
            step = parent_id
            for _ in range(_MAX_TREE_WALK):
                above = connection.execute(_SQL_AGENT_ABOVE, (*key, step)).fetchone()
                if above is None:
                    break
                involved.add(str(above[1]))
                step = str(above[0])
            # And the agents whose work is below this work: the answer was
            # built on what they answered, so one of them would be judging
            # its own work at one remove. The checks down there are not
            # work, and the agents that ran them are not counted.
            seen = {child.id}
            pending = [child.id]
            while pending and len(seen) <= _MAX_TREE_WALK:
                rows = connection.execute(
                    _SQL_WORK_BELOW, (*key, pending.pop(0), _MAX_TREE_WALK)
                ).fetchall()
                for below, agent in rows:
                    if str(below) not in seen:
                        seen.add(str(below))
                        pending.append(str(below))
                        involved.add(str(agent))
            why: tuple[SkipReason, str] | None = None
            ceiling = ""
            if not _usable_link(child, link):
                why = ("invalid", f"the stored delegation of task {child.id} is not valid")
            elif verifier is None or verifier.status != "enabled":
                why = ("verifier_unavailable", f"agent {name} is gone or switched off")
            elif verifier.id in involved:
                why = (
                    "not_independent",
                    f"agent {name} did this work, asked for it, is above it in its tree, or "
                    "did work below it that the answer is built on: an agent does not check "
                    "work it has a part in",
                )
            elif (
                marked
                or parent is None
                or parent.status in {"completed", "failed", "cancelled"}
                # A parent that is running waits for this work only if the
                # run that is going on is the one that asked for it: it then
                # ends by delegating, and its task waits. Any other run was
                # started without this answer (the deadline passed, or the
                # work had failed and a person put it back) and has been
                # shown how the work stood then.
                or (parent.status == "running" and link[2] != parent.runs)
            ):
                why = (
                    "nobody_waits",
                    f"task {parent_id}, which asked for the work, is over or went on without "
                    "waiting: nobody would read the verdict",
                )
            elif (
                int(connection.execute(_SQL_COUNT_TREE, (*key, root)).fetchone()[0]) + 1
                >= MAX_TREE_TASKS
            ):
                why = (
                    "tree_limit",
                    f"the tree of task {root} already has {MAX_TREE_TASKS} tasks, and a check "
                    "is a task of the tree like any other",
                )
            elif (
                parent is not None
                and int(
                    connection.execute(
                        _SQL_COUNT_CHAIN, (*key, parent.chain_root or parent.id)
                    ).fetchone()[0]
                )
                >= MAX_CHAIN_TASKS
            ):
                why = (
                    "chain_limit",
                    f"the work task {parent_id} is part of already led to {MAX_CHAIN_TASKS} "
                    "more tasks, and that is as many as it may",
                )
            else:
                try:
                    ceiling = checking_ceiling(
                        Authority.model_validate_json(str(link[6]))
                    ).model_dump_json()
                except ValidationError:
                    why = ("invalid", f"the stored authority of task {child.id} is not valid")
            if why is not None or verifier is None or parent is None:
                reason, note = why or ("invalid", "a stored row could not be used")
                append_record(
                    connection,
                    scope,
                    _skipped_entry(child, parent_id, asking_id, name, reason),
                    now,
                )
                return _Checked(
                    skipped=reason,
                    note=f"the answer of task {child.id} is not checked: {note}",
                )
            depth = link[4]
            task_id = insert_task(
                connection,
                scope,
                verifier,
                VERIFICATION_OBJECTIVE,
                now=now,
                actor=VERIFICATION_ACTOR,
                delegated_by=parent,
                delegation={
                    "verifies_task": child.id,
                    "verifies_agent": child.agent_id,
                    "for_task": parent_id,
                    "for_agent": asking_id,
                    "delegation_depth": depth,
                    "root_task": root,
                    "payer": payer,
                    "authority_sha256": hashlib.sha256(ceiling.encode("utf-8")).hexdigest(),
                    **({} if deadline is None else {"wait_until": deadline}),
                },
            )
            connection.execute(
                _SQL_INSERT_CHECK,
                (
                    *key,
                    task_id,
                    verifier.id,
                    parent_id,
                    asking_id,
                    link[2],
                    root,
                    depth,
                    payer,
                    ceiling,
                    _stamp(now),
                    deadline,
                    child.id,
                    # Chosen now: the work was answered before this token
                    # existed. It goes into no record and no view.
                    new_verdict_token(),
                ),
            )
            return _Checked(task_id=task_id, agent_id=verifier.id)
    except StorageError as exc:
        # The step was undone, and with it any record it wrote. That a
        # check was due and is not there is still said, in a step of its
        # own: an answer nobody checked must not look like one nobody was
        # to check.
        _record_alone(
            database,
            connection,
            scope,
            _skipped_entry(child, parent_id, asking_id, name or "", "failed"),
            now,
        )
        return _Checked(
            skipped="failed",
            note=(
                f"the check of task {child.id} could not be queued, and its answer is not "
                f"checked: {exc.message}"
            ),
        )


def _skipped_entry(
    child: TaskRecord, parent_id: str, asking_id: str, verifier: str, reason: SkipReason
) -> AuditEntry:
    """The record of a check that was due for ``child``'s answer and was
    not queued."""
    return AuditEntry(
        type=VERIFICATION_SKIPPED,
        actor=VERIFICATION_ACTOR,
        data={
            "task": child.id,
            "agent": child.agent_id,
            "for_task": parent_id,
            "for_agent": asking_id,
            "verifier": verifier,
            "reason": reason,
        },
    )


def _record_alone(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    entry: AuditEntry,
    now: datetime,
) -> None:
    """Append ``entry`` in a step of its own, after the step it is about
    was undone. If even that can't be written, the ending it belongs to is
    still recorded: the caller reports the failure in what it returns."""
    try:
        with database.step(connection):
            append_record(connection, scope, entry, now)
    except StorageError:
        pass


def _usable_link(child: TaskRecord, link: tuple[object, ...]) -> bool:
    """Whether the delegation row of ``child`` is one a check can be hung
    beside: every value a check's row copies from it is what a delegation
    writes (the same model the reads use). A row somebody edited is copied
    nowhere."""
    try:
        DelegationRecord(
            task_id=child.id,
            agent_id=child.agent_id,
            parent_task_id=str(link[0]),
            parent_agent_id=str(link[1]),
            parent_run=link[2],  # type: ignore[arg-type]  # validated by the model
            root_task_id=str(link[3]),
            depth=link[4],  # type: ignore[arg-type]
            payer_agent_id=str(link[5]),
            authority=str(link[6]),
            created_at=_moment(link[10], "a delegation"),
            wait_until=_optional_moment(link[7], "a delegation"),
            verifies=str(link[8]),
        )
    except (ValidationError, StorageError):
        return False
    return (
        isinstance(link[2], int)
        and isinstance(link[4], int)
        and all(re.fullmatch(IDENTIFIER_PATTERN, str(link[index])) is not None for index in (1, 5))
    )


def _withdraw_checks(
    connection: Connection,
    scope: Scope,
    agent_id: str,
    *,
    off: bool,
    checker: str | None,
    changed: bool,
    actor: str,
    now: datetime,
) -> None:
    """Cancel the queued checks that the change of agent ``agent_id`` left
    with nobody to run them or nobody who asked for them, each with its
    record, in the write that changes the agent.

    * ``off``: the agent is not enabled after this write. A check queued
      for it would never be claimed, and a task that waits without a
      deadline would wait for it for ever.
    * ``changed``: who checks what the agent delegates is someone else now
      (``checker``), or nobody. The checks queued for the agent named
      before were asked for by a configuration that no longer says so.

    A check that is running is left to end: its run is bounded, and the
    verdict of a check that was withdrawn meanwhile is advice like any
    other. A cancelled check gives no verdict, so the task that waits is
    shown the answer as not checked (decision 36)."""
    key = (scope.user_id, scope.workspace_id)
    rows: list[tuple[object, ...]] = []
    if off:
        rows += connection.execute(_SQL_QUEUED_CHECKS_BY, (*key, agent_id, *key)).fetchall()
    if changed:
        rows += [
            row
            for row in connection.execute(_SQL_QUEUED_CHECKS_FOR, (*key, agent_id, *key)).fetchall()
            if str(row[1]) != checker
        ]
    moment = _stamp(now)
    done: set[str] = set()
    for task, verifier, parent, subject in rows:
        if str(task) in done:
            continue
        done.add(str(task))
        connection.execute(_SQL_CANCEL_TASK, (moment, moment, *key, str(task)))
        append_record(
            connection,
            scope,
            AuditEntry(
                type=TASK_CANCELLED,
                actor=actor,
                data={
                    "task": str(task),
                    "agent": str(verifier),
                    "because": VERIFIER_WITHDRAWN,
                    "above": str(parent),
                    "verifies_task": str(subject),
                },
            ),
            now,
        )


def _record_verdict(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    check: TaskRecord,
    link: tuple[object, ...],
    outcome: TaskOutcome,
    now: datetime,
) -> _Checked:
    """Read the verdict of a check that has just completed and store it,
    with its audit record, inside the write that completed the check.

    The verdict is read once, here, by :func:`parse_verdict`, and kept: what
    a parent's run and a person are shown later is this row, not a second
    reading of the answer. An answer with no verdict that can be read is
    ``unsure`` and says so (``parsed`` is 0). The audit record holds the
    word and the tasks, never the checker's reason. Nothing else is written:
    a verdict changes no task.
    """
    key = (scope.user_id, scope.workspace_id)
    verdict, parsed, reason = parse_verdict(outcome.result, str(link[9]))
    try:
        with database.step(connection):
            connection.execute(
                _SQL_INSERT_VERDICT,
                (*key, check.id, str(link[8]), verdict, 1 if parsed else 0, reason, _stamp(now)),
            )
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=VERIFICATION_VERDICT,
                    actor=VERIFICATION_ACTOR,
                    execution_id=outcome.execution_id,
                    data={
                        "task": check.id,
                        "agent": check.agent_id,
                        "run": check.runs,
                        "verifies_task": str(link[8]),
                        "for_task": str(link[0]),
                        "verdict": verdict,
                        "parsed": parsed,
                    },
                ),
                now,
            )
    except StorageError as exc:
        # As in ``queue_verification``: the step and its record are undone,
        # and that there is no verdict is recorded by itself.
        _record_alone(
            database,
            connection,
            scope,
            AuditEntry(
                type=VERIFICATION_SKIPPED,
                actor=VERIFICATION_ACTOR,
                execution_id=outcome.execution_id,
                data={
                    "task": str(link[8]),
                    "check": check.id,
                    "for_task": str(link[0]),
                    "for_agent": str(link[1]),
                    "verifier": check.agent_id,
                    "reason": "failed",
                },
            ),
            now,
        )
        return _Checked(
            skipped="failed",
            note=f"the verdict of task {check.id} could not be stored: {exc.message}",
        )
    return _Checked(verdict=verdict, parsed=parsed)


# ---------------------------------------------------------------- proposals
class _Proposed:
    """What the end of a task did about proposing its answer as knowledge,
    for ``Finished``."""

    def __init__(self, *, proposal_id: str = "", skipped: str = "", note: str = "") -> None:
        self.proposal_id, self.skipped, self.note = proposal_id, skipped, note


def new_proposal_id() -> str:
    return f"kp_{uuid.uuid4().hex[:16]}"


def propose_answer(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    child: TaskRecord,
    link: tuple[object, ...],
    outcome: TaskOutcome,
    now: datetime,
    *,
    marked: bool = False,
) -> _Proposed:
    """Store the answer of ``child`` as a proposal for the workspace's
    project knowledge, inside the write transaction that completed it
    (ADR-0021, section 18). ``link`` is the child's delegation row
    (``_SQL_LINK``).

    Nothing a model said decides any of this. Whether there is a proposal
    is the stored configuration of the agent that asked for the work, read
    now (``propose_knowledge``). What is proposed is the text the worker
    prepared (``outcome.proposable``: the answer in a document's form,
    cleaned of secrets after it was put in that form), whole. **This
    function changes no character of it**: a text that was cleaned and is
    then normalized can spell a secret plainly again (section 18.10, H1).
    A text that a document's form would still change is not proposed
    (``not_canonical``), also where nobody prepared one and the stored
    result is all there is. No title, no tag and no summary comes from a
    model. An answer nobody is going to read (a cancelled tree, a task
    that is over, an agent that is switched off) is not proposed either.
    A proposal is a row no retrieval reads, and no task: nothing waits for
    it, so a proposal nobody decides holds nothing up.

    A proposal that is due and is not stored leaves a
    ``knowledge.proposal_skipped`` record with the reason. The step is a
    savepoint: whatever goes wrong in it is undone and reported, in a
    record of its own, and the child's ending stays recorded.
    """
    key = (scope.user_id, scope.workspace_id)
    parent_id, asking_id = str(link[0]), str(link[1])
    try:
        with database.step(connection):
            asking = _get_agent(connection, scope, asking_id)
            if asking is None or not asking.config.propose_knowledge:
                return _Proposed()
            prepared = outcome.proposable
            text = (prepared if prepared is not None else outcome.result or "").strip()
            digest = content_hash(text)
            why: tuple[ProposalSkip, str] | None = None
            unusable = why_not_text(text)
            parent = _get_task(connection, scope, parent_id)
            if not _usable_link(child, link):
                why = ("invalid", f"the stored delegation of task {child.id} is not valid")
            elif asking.status != "enabled":
                why = ("asker_disabled", f"agent {asking_id}, which asked for it, is switched off")
            elif (
                marked
                or parent is None
                or parent.status in FINAL_STATUSES
                # The rule a check has (``queue_verification``): a parent
                # that is running waits for this work only if the run that
                # is going on is the one that asked for it.
                or (parent.status == "running" and link[2] != parent.runs)
            ):
                why = (
                    "nobody_waits",
                    "the task that asked for it was cancelled, is over or went on without it",
                )
            elif len(outcome.result or "") >= MAX_RESULT_CHARS:
                # The stored answer may have been cut to that length, and a
                # text with its end missing is not proposed.
                why = (
                    "too_long",
                    "it is as long as an answer may be stored, so its end may be missing",
                )
            elif unusable == "empty" or not proposal_text(text):
                why = ("empty", "there is no text in it")
            elif unusable == "too_long":
                why = (
                    "too_long",
                    "it is longer than a proposal may be, and a text is not proposed with "
                    "its end cut off",
                )
            elif proposal_text(text) != text:
                why = (
                    "not_canonical",
                    "putting it in a document's form would change it after its secrets were "
                    "removed, and that could spell one of them again",
                )
            elif unusable is not None:
                why = (
                    unusable,
                    "it holds characters a terminal does not draw (controls, unassigned or "
                    "invisible ones), so a person could not read all of what would be stored",
                )
            elif connection.execute(_SQL_PROPOSAL_BY_HASH, (*key, digest)).fetchone() is not None:
                why = (
                    "duplicate",
                    "this exact text was proposed before, and a person is asked about a text once",
                )
            elif (
                int(connection.execute(_SQL_COUNT_PENDING_PROPOSALS, key).fetchone()[0])
                >= MAX_PENDING_PROPOSALS
            ):
                why = (
                    "queue_full",
                    f"{MAX_PENDING_PROPOSALS} proposals already wait for a person "
                    "(`vanthor knowledge proposals list`), and that is as many as may",
                )
            if why is not None:
                reason, note = why
                append_record(
                    connection,
                    scope,
                    _proposal_skipped(child, parent_id, asking_id, reason, outcome),
                    now,
                )
                return _Proposed(
                    skipped=reason,
                    note=f"the answer of task {child.id} is not proposed as knowledge: {note}",
                )
            proposal_id = new_proposal_id()
            root = str(link[3])
            (seq,) = connection.execute(_SQL_NEXT_PROPOSAL_SEQ, key).fetchone()
            connection.execute(
                _SQL_INSERT_PROPOSAL,
                (
                    *key,
                    proposal_id,
                    child.id,
                    child.agent_id,
                    parent_id,
                    asking_id,
                    root,
                    text,
                    digest,
                    len(text),
                    _stamp(now),
                    int(seq),
                ),
            )
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=KNOWLEDGE_PROPOSED,
                    actor=PROPOSAL_ACTOR,
                    execution_id=outcome.execution_id,
                    data={
                        "proposal": proposal_id,
                        "task": child.id,
                        "agent": child.agent_id,
                        "run": child.runs,
                        "for_task": parent_id,
                        "for_agent": asking_id,
                        "root_task": root,
                        "chars": len(text),
                        # Under the audit key, worked out by the worker: a
                        # plain hash of a short answer can be confirmed by
                        # guessing (ADR-0018). Left out without a key.
                        **({"text_digest": outcome.answer_digest} if outcome.answer_digest else {}),
                    },
                ),
                now,
            )
            return _Proposed(proposal_id=proposal_id)
    except StorageError as exc:
        # The step was undone, and with it any record it wrote. That a
        # proposal was due and is not there is still said, in a step of
        # its own.
        _record_alone(
            database,
            connection,
            scope,
            _proposal_skipped(child, parent_id, asking_id, "failed", outcome),
            now,
        )
        return _Proposed(
            skipped="failed",
            note=(
                f"the answer of task {child.id} could not be proposed as knowledge: {exc.message}"
            ),
        )


def _proposal_skipped(
    child: TaskRecord, parent_id: str, asking_id: str, reason: ProposalSkip, outcome: TaskOutcome
) -> AuditEntry:
    """The record of a proposal that was due for ``child``'s answer and was
    not stored. Names and a reason, never the text."""
    return AuditEntry(
        type=KNOWLEDGE_PROPOSAL_SKIPPED,
        actor=PROPOSAL_ACTOR,
        execution_id=outcome.execution_id,
        data={
            "task": child.id,
            "agent": child.agent_id,
            "for_task": parent_id,
            "for_agent": asking_id,
            "reason": reason,
        },
    )


# ---------------------------------------------------------------- triggers
def fire_triggers(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    ended: TaskRecord | None,
    now: datetime,
) -> tuple[tuple[Fired, ...], tuple[TriggerNotice, ...]]:
    """Apply the agent's enabled triggers to a task that has just ended,
    inside the write transaction that ended it.

    A task that is ``completed`` or ``failed`` has ended. One that went back
    to the queue has not, and one a person cancelled never sets anything
    off. (Neither does one that failed without ever having run: ``finish``
    does not ask for it.) For each trigger that matches, one task is queued
    for its agent, or nothing is and a ``trigger.skipped`` record says why:

    * the chain is as deep as it may be, or has as many tasks as it may;
    * the agent the task would be for is disabled or gone.

    A trigger that already queued a task for this source task (the task
    failed, a person retried it, it ended again) is passed over without a
    word: it happened.

    Each trigger is a step of its own (a savepoint). What goes wrong with
    one is undone for that one and comes back as a notice. The ending is
    recorded whatever a trigger does.
    """
    if ended is None or ended.status not in {"completed", "failed"}:
        return (), ()
    key = (scope.user_id, scope.workspace_id)
    fired: list[Fired] = []
    notices: list[TriggerNotice] = []
    rows = connection.execute(
        _SQL_TRIGGERS_FOR, (*key, ended.agent_id, ended.status, MAX_TRIGGERS_PER_SOURCE)
    ).fetchall()
    for row in rows:
        trigger_id = str(row[0])[:64]
        try:
            with database.step(connection):
                trigger = trigger_record(scope, row)
                already = connection.execute(
                    _SQL_TASK_OF_TRIGGER, (*key, trigger.id, ended.id)
                ).fetchone()
                if already is not None:
                    continue
                depth = ended.chain_depth + 1
                root = ended.chain_root or ended.id
                target = _get_agent(connection, scope, trigger.target_agent_id)
                why: tuple[TriggerNoticeKind, str] | None = None
                if depth > MAX_CHAIN_DEPTH:
                    why = (
                        "depth_limit",
                        f"task {ended.id} is already {ended.chain_depth} follow-up(s) deep in "
                        f"its chain, and a chain is at most {MAX_CHAIN_DEPTH} deep",
                    )
                elif (
                    int(connection.execute(_SQL_COUNT_CHAIN, (*key, root)).fetchone()[0])
                    >= MAX_CHAIN_TASKS
                ):
                    why = (
                        "chain_limit",
                        f"the chain that began with task {root} already has {MAX_CHAIN_TASKS} "
                        "triggered or delegated tasks, and that is as many as one chain may "
                        "have",
                    )
                elif target is None or target.status != "enabled":
                    why = (
                        "target_unavailable",
                        f"agent {trigger.target_agent_id} is disabled, and a trigger queues "
                        "nothing behind a switch that is off",
                    )
                if why is not None or target is None:
                    kind, reason = why or ("target_unavailable", "its agent is gone")
                    connection.execute(_SQL_TRIGGER_SKIPPED, (_stamp(now), *key, trigger.id))
                    append_record(
                        connection,
                        scope,
                        AuditEntry(
                            type=TRIGGER_SKIPPED,
                            actor=TRIGGER_ACTOR,
                            data={
                                "trigger": trigger.id,
                                "source_task": ended.id,
                                "agent": trigger.target_agent_id,
                                "reason": kind,
                                "depth": depth,
                            },
                        ),
                        now,
                    )
                    notices.append(
                        TriggerNotice(
                            trigger_id=trigger.id,
                            source_task_id=ended.id,
                            kind=kind,
                            message=(
                                f"trigger {trigger.id} queued nothing after task {ended.id}: "
                                f"{reason}"
                            ),
                        )
                    )
                    continue
                # The objective is the trigger's own, as a person stored it.
                # Nothing of the task that ended goes into it.
                task_id = insert_task(
                    connection,
                    scope,
                    target,
                    trigger.objective,
                    now=now,
                    actor=TRIGGER_ACTOR,
                    max_attempts=trigger.max_attempts,
                    trigger_id=trigger.id,
                    source=ended,
                )
                connection.execute(
                    _SQL_TRIGGER_FIRED, (_stamp(now), task_id, _stamp(now), *key, trigger.id)
                )
                fired.append(
                    Fired(
                        trigger_id=trigger.id,
                        source_task_id=ended.id,
                        agent_id=target.id,
                        task_id=task_id,
                        depth=depth,
                    )
                )
        except StorageError as exc:
            notices.append(
                TriggerNotice(
                    trigger_id=trigger_id,
                    source_task_id=ended.id,
                    kind="failed",
                    message=(
                        f"trigger {trigger_id} could not be applied after task {ended.id} and "
                        f"queued nothing: {exc.message}. `vanthor agents trigger disable "
                        f"{trigger_id}` keeps it from being tried"
                    ),
                )
            )
    return tuple(fired), tuple(notices)


def trigger_record(scope: Scope, row: tuple[object, ...]) -> TriggerRecord:
    """A stored row as a trigger. One that does not validate is a storage
    error, never a guess at what was meant."""
    what = f"the stored trigger {str(row[0])[:64]}"
    try:
        return TriggerRecord(
            id=str(row[0]),
            scope=scope,
            source_agent_id=str(row[1]),
            on=row[2],  # type: ignore[arg-type]  # validated by the model
            target_agent_id=str(row[3]),
            objective=str(row[4]),
            status=row[5],  # type: ignore[arg-type]
            max_attempts=row[6],  # type: ignore[arg-type]
            fired=row[7],  # type: ignore[arg-type]
            skipped=row[8],  # type: ignore[arg-type]
            last_fired_at=_optional_moment(row[9], what),
            last_task_id=str(row[10]),
            revision=str(row[11]),
            created_at=_moment(row[12], what),
            updated_at=_moment(row[13], what),
        )
    except ValidationError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


# ---------------------------------------------------------------- checks
def _check_limit(limit: int) -> None:
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIST_LIMIT}")


def _check_lease(lease_seconds: float) -> None:
    if not MIN_LEASE_SECONDS <= lease_seconds <= MAX_LEASE_SECONDS:
        raise StorageError(
            f"a lease must last {MIN_LEASE_SECONDS:g} to {MAX_LEASE_SECONDS:g} seconds"
        )


def _held(connection: Connection, scope: Scope, task_id: str, lease_token: str) -> datetime | None:
    """The hard end of the claim ``lease_token`` names, or None when the
    task is not running under that token (any more)."""
    row = connection.execute(
        _SQL_GET_LEASE, (scope.user_id, scope.workspace_id, task_id)
    ).fetchone()
    if row is None or row[0] != "running" or not lease_token:
        return None
    if not hmac.compare_digest(str(row[1]).encode(), lease_token.encode()):
        return None
    return _moment(row[2], f"the lease of task {task_id}")


def _unresolved_effects(
    connection: Connection, scope: Scope, task_id: str, run: int | None
) -> list[tuple[int, int, str, str]]:
    """The recorded tool calls of the task (of ``run``, or of all its runs)
    that ended without an answer or never ended, of tools that are not safe
    to repeat, that no person has looked at: ``(run, seq, tool, code)``.
    Only asked of a database that has the table (EFFECTS_VERSION)."""
    rows = connection.execute(
        _SQL_UNRESOLVED_EFFECTS, (scope.user_id, scope.workspace_id, task_id, run, run)
    ).fetchall()
    return [(int(r), int(seq), str(tool), str(code)) for r, seq, tool, code in rows]


def _effect_message(unresolved: list[tuple[int, int, str, str]]) -> str:
    """The sentence stored with a task that is not tried again for it. The
    names are tool names (checked when the row was written) and the codes
    are the harness's own: nothing of it is a model's text."""
    calls = ", ".join(
        f"{tool} (run {run}: {code or 'the run ended while it was under way'})"
        for run, _seq, tool, code in unresolved[:5]
    )
    more = f" and {len(unresolved) - 5} more" if len(unresolved) > 5 else ""
    return (
        f"{len(unresolved)} tool call(s) of it ended without an answer, so what they "
        f"changed is not known: {calls}{more}. The task is not tried again until a person "
        "has looked"
    )


def _one_at_a_time(connection: Connection, scope: Scope, agent_id: str) -> bool:
    agent = _get_agent(connection, scope, agent_id)
    return agent is not None and agent.config.one_at_a_time


def _existing(connection: Connection, scope: Scope, task_id: str) -> TaskRecord:
    task = _get_task(connection, scope, task_id)
    if task is None:
        raise StorageError(f"there is no task {task_id} for {scope}")
    return task


def _agent_entry(
    type_: str,
    actor: str,
    agent_id: str,
    status: str,
    config: AgentConfig,
    document: str,
    confirmation: str,
) -> AuditEntry:
    """The record of what a person decided about an agent: what it may be
    shown, what was approved beforehand, and the hash of all of it."""
    try:
        return AuditEntry(
            type=type_,
            actor=actor,
            data={
                "agent": agent_id,
                "status": status,
                "tools": list(config.tools),
                "preapproved": list(config.preapproved),
                # Amounts as text, or null: what the agent may spend is a
                # decision like what it may be shown.
                "budget_day": None if config.budget_day is None else _money(config.budget_day),
                "budget_month": (
                    None if config.budget_month is None else _money(config.budget_month)
                ),
                "config_sha256": config_hash(document),
                "confirmation": confirmation,
                # Who it may hand work to is a decision like its tools
                # (ADR-0021). Named only when there is someone.
                **({"delegates": list(config.delegates)} if config.delegates else {}),
                **(
                    {"wait_at_most_seconds": config.wait_at_most_seconds}
                    if config.wait_at_most_seconds is not None
                    else {}
                ),
                # And who checks what it delegates (section 17).
                **({"verify_with": config.verify_with} if config.verify_with else {}),
            },
        )
    except ValueError as exc:
        # No record, no change.
        raise StorageError("this change can't be described in one audit record") from exc


# ---------------------------------------------------------------- reading rows
def _get_agent(connection: Connection, scope: Scope, agent_id: str) -> AgentRecord | None:
    row = connection.execute(
        _SQL_GET_AGENT, (scope.user_id, scope.workspace_id, agent_id)
    ).fetchone()
    return None if row is None else _agent_record(scope, row)


def _get_task(connection: Connection, scope: Scope, task_id: str) -> TaskRecord | None:
    row = connection.execute(_SQL_GET_TASK, (scope.user_id, scope.workspace_id, task_id)).fetchone()
    return None if row is None else _task_record(scope, row)


def _agent_record(scope: Scope, row: tuple[object, ...]) -> AgentRecord:
    agent_id, status, config, revision, created_at, updated_at = row
    what = f"the stored agent {agent_id}"
    try:
        return AgentRecord(
            id=str(agent_id),
            scope=scope,
            status=status,  # type: ignore[arg-type]  # validated by the model
            config=AgentConfig.model_validate_json(str(config)),
            revision=str(revision),
            created_at=_moment(created_at, what),
            updated_at=_moment(updated_at, what),
        )
    except ValidationError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _task_record(scope: Scope, row: tuple[object, ...]) -> TaskRecord:
    what = f"the stored task {row[0]}"
    try:
        return TaskRecord(
            id=str(row[0]),
            scope=scope,
            agent_id=str(row[1]),
            objective=str(row[2]),
            status=row[3],  # type: ignore[arg-type]  # validated by the model
            attempts=row[4],  # type: ignore[arg-type]
            max_attempts=row[5],  # type: ignore[arg-type]
            runs=row[6],  # type: ignore[arg-type]
            available_at=_moment(row[7], what),
            created_at=_moment(row[8], what),
            updated_at=_moment(row[9], what),
            started_at=_optional_moment(row[10], what),
            finished_at=_optional_moment(row[11], what),
            lease_owner=str(row[12]),
            lease_expires_at=_optional_moment(row[13], what),
            execution_id=str(row[14]),
            result=None if row[15] is None else str(row[15]),
            error_code=str(row[16]),
            error_message=str(row[17]),
            hand_backs=row[18],  # type: ignore[arg-type]
            dedupe_key=str(row[19]),
            schedule_id=str(row[20]),
            scheduled_for=_optional_moment(row[21], what),
            trigger_id=str(row[22]),
            source_task_id=str(row[23]),
            chain_root=str(row[24]),
            chain_depth=row[25],  # type: ignore[arg-type]
        )
    except ValidationError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _run_record(row: tuple[object, ...]) -> RunRecord:
    what = f"the stored run {row[1]} of task {row[0]}"
    cost: Decimal | None = None
    if row[16] is not None:
        try:
            cost = Decimal(str(row[16]))
        except InvalidOperation:
            raise StorageError(f"{what} has a cost that is not an amount") from None
    try:
        return RunRecord(
            task_id=str(row[0]),
            run=row[1],  # type: ignore[arg-type]  # validated by the model
            agent_id=str(row[2]),
            worker=str(row[3]),
            started_at=_moment(row[4], what),
            finished_at=_optional_moment(row[5], what),
            outcome=str(row[6]),
            counted=bool(row[7]),
            execution_id=str(row[8]),
            error_code=str(row[9]),
            iterations=row[10],  # type: ignore[arg-type]
            tool_calls=row[11],  # type: ignore[arg-type]
            model_calls=row[12],  # type: ignore[arg-type]
            input_tokens=row[13],  # type: ignore[arg-type]
            output_tokens=row[14],  # type: ignore[arg-type]
            currency=str(row[15]),
            cost=cost,
        )
    except ValidationError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _metrics(agent_id: str, tasks: dict[str, int], runs: list[RunRecord]) -> AgentMetrics:
    """Add up one agent's runs. Amounts are added as decimals, per currency."""
    in_progress = [run for run in runs if run.outcome == RUNNING]
    # A run that completed and was not counted delegated (ADR-0021): its
    # attempt was given back, and it is a run like any other in every sum
    # here. A hand-back never completed.
    ended = [
        run for run in runs if run.outcome != RUNNING and (run.counted or run.outcome == COMPLETED)
    ]
    handed_back = [
        run
        for run in runs
        if run.outcome != RUNNING and not run.counted and run.outcome != COMPLETED
    ]
    abandoned = [run for run in ended if run.outcome == ABANDONED]
    completed = [run for run in ended if run.outcome == COMPLETED]
    timed = [
        seconds
        for run in ended
        if run.outcome != ABANDONED and (seconds := run.seconds) is not None
    ]
    costs: dict[str, Decimal] = {}
    unknown = 0
    for run in ended:
        if run.cost is not None and run.currency:
            costs[run.currency] = costs.get(run.currency, Decimal(0)) + run.cost
        elif run.model_calls:
            unknown += 1
    return AgentMetrics(
        agent_id=agent_id,
        tasks=tuple((status, tasks.get(status, 0)) for status in TASK_STATUSES),
        runs=len(ended),
        completed=len(completed),
        failed=len(ended) - len(completed) - len(abandoned),
        abandoned=len(abandoned),
        handed_back=len(handed_back),
        in_progress=len(in_progress),
        average_seconds=sum(timed) / len(timed) if timed else None,
        longest_seconds=max(timed) if timed else None,
        iterations=sum(run.iterations for run in ended),
        tool_calls=sum(run.tool_calls for run in ended),
        model_calls=sum(run.model_calls for run in ended),
        input_tokens=sum(run.input_tokens for run in ended),
        output_tokens=sum(run.output_tokens for run in ended),
        costs=tuple(sorted(costs.items())),
        cost_unknown=unknown,
        last_run_at=max((run.started_at for run in runs), default=None),
        oldest_run_at=min((run.started_at for run in runs), default=None),
    )


def queued_by(connection: Connection, scope: Scope, task_id: str) -> str:
    """The actor that queued ``task_id``, or '' when nothing says: no such
    task (it was pruned), a task from before the account was recorded, or a
    database from before the column. Inside the caller's transaction."""
    if schema_version(connection) < QUEUED_BY_VERSION:
        return ""
    row = connection.execute(
        _SQL_QUEUED_BY, (scope.user_id, scope.workspace_id, task_id)
    ).fetchone()
    return "" if row is None else str(row[0])


def read_queued_by(path: Path, scope: Scope, task_id: str) -> str:
    """:func:`queued_by` for a command that only looks: it creates no file
    and runs no migration."""
    if not path.is_file():
        return ""
    database = SQLiteDatabase(path, label="agent database", read_only=True)
    with database.transaction(write=False) as connection:
        if connection.execute(_SQL_TABLE_EXISTS, ("agent_tasks",)).fetchone() is None:
            return ""
        return queued_by(connection, scope, task_id)
