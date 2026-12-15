"""The audit log interface and its hash chain (ADR-0018).

Security-relevant events (policy decisions, approvals, plugin and policy
changes) are appended here and nowhere else. This module says *what* an audit
log does and has no SQL in it. The SQLite adapter is
:mod:`vanthor.memory.sqlite_security`.

Three rules hold for every adapter:

* **Append-only.** There is no method that changes or removes a record.
* **Scoped.** A record belongs to one user and workspace, each scope has its
  own sequence and its own chain, and no call reads across scopes.
* **No content.** A record names tools, decisions and digests. It never holds
  tool arguments, tool results or conversation text: what can't be deleted
  must not collect what a person may one day want deleted. The digest of a
  call's arguments is keyed (:func:`arguments_digest`), because an unkeyed
  hash of a small value can simply be guessed.

**The hash chain.** Every record stores the hash of the record before it in
its scope, and its own hash over all of its fields. Changing, removing or
reordering a record breaks the chain at that point, and :func:`verify_chain`
says where. The chain has no secret in it. It shows that the log was not
edited by accident or by someone who didn't recompute the hashes. It does not
stop someone who can write the file from rewriting the log and every hash
after the change, and it can't see that the newest records were cut off
unless the head hash was noted somewhere else.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from vanthor.memory.store import Scope

CHAIN_VERSION = 1
# The "previous hash" of a scope's first record.
GENESIS_HASH = "0" * 64
HASH_PATTERN = r"^[0-9a-f]{64}$"
EVENT_TYPE_PATTERN = r"^[a-z][a-z_]*(\.[a-z][a-z_]*)+$"
MAX_ACTOR_CHARS = 80
MAX_DATA_CHARS = 4000
ARGUMENT_KEY_BYTES = 32
# An audit record is not tied to an execution when a person made the change
# from the command line.
NO_EXECUTION = ""

# The event types VANTHOR writes. A record's type is not restricted to these
# (a later version may add some, and an old log must still verify), so this
# is documentation that the code can also use.
POLICY_ALLOWED = "policy.allowed"
POLICY_DENIED = "policy.denied"
POLICY_CHANGED = "policy.changed"
APPROVAL_GRANTED = "approval.granted"
APPROVAL_DECLINED = "approval.declined"
TOOL_REJECTED = "tool.rejected"
PLUGIN_ENABLED = "plugin.enabled"
PLUGIN_DISABLED = "plugin.disabled"
PLUGIN_REFUSED = "plugin.refused"
# Slice 2: spending budgets, secret mappings, and runs that were stopped.
BUDGET_CHANGED = "budget.changed"
BUDGET_RELEASED = "budget.released"
SECRET_MAPPED = "secret.mapped"  # noqa: S105 - an event type
SECRET_UNMAPPED = "secret.unmapped"  # noqa: S105 - an event type
RUN_CANCELLED = "run.cancelled"
# v0.5: agents and their task queue (ADR-0020). An agent being registered or
# changed is a person's decision. The ``task.`` records are the trail of
# background work: who put a task in the queue, which worker took it, how
# its run ended, and what happened to it when a worker died.
AGENT_CREATED = "agent.created"
AGENT_CHANGED = "agent.changed"
TASK_ENQUEUED = "task.enqueued"
TASK_CLAIMED = "task.claimed"
TASK_FINISHED = "task.finished"
TASK_LEASE_EXPIRED = "task.lease_expired"
TASK_CANCELLED = "task.cancelled"
TASK_REQUEUED = "task.requeued"
# v0.5 slice 2: schedules. Storing or changing one is a person's decision,
# like an agent. A firing that queues a task is a ``task.enqueued`` record
# that names the schedule and says how many firings went by without one.
SCHEDULE_CREATED = "schedule.created"
SCHEDULE_CHANGED = "schedule.changed"
# What the harness did to a schedule by itself (the review of slice 2):
# switched it off after too many failed tasks in a row, or put its next
# moment back on the grid after a clock that was wrong.
SCHEDULE_AUTO_DISABLED = "schedule.auto_disabled"
SCHEDULE_REALIGNED = "schedule.realigned"
# v0.5 slice 3: triggers. Storing or changing one is a person's decision,
# like a schedule. A trigger that queues a task is a ``task.enqueued`` record
# that names the trigger and the task that set it off. A trigger that was due
# and queued nothing (the chain was at its bound, the agent it is for is
# switched off) says so here, with the reason.
TRIGGER_CREATED = "trigger.created"
TRIGGER_CHANGED = "trigger.changed"
TRIGGER_SKIPPED = "trigger.skipped"
# v0.5 slice 4: retention. A prune removes finished tasks, their runs and
# their stored events, and never a record of this log. What it removed is
# said here, in the transaction that removes it: counts and the moments it
# cut at, never an objective or an answer.
RETENTION_PRUNED = "retention.pruned"
# v0.6: delegation (ADR-0021). A task that a run delegated is a
# ``task.enqueued`` record whose actor is ``delegation`` and which names the
# task and the run that asked, the depth and whose budget pays. A delegation
# that was asked for and queued nothing says so here, with the reason: a
# model reaching a bound or naming an agent it may not use is worth knowing.
DELEGATION_REFUSED = "delegation.refused"
# v0.6 slice 3: verification (ADR-0021, section 17). A task the harness
# queued to check a delegated answer is a ``task.enqueued`` record whose
# actor is ``verification`` and which names the task it checks. A check
# that was due and was not queued says so here, with the reason. And the
# verdict the harness read from a check's answer is a record of its own,
# written with the ending of the checking task: the word, whether it could
# be read, and the tasks it is about. Never the checker's reason.
VERIFICATION_SKIPPED = "verification.skipped"
VERIFICATION_VERDICT = "verification.verdict"
# v0.6 slice 4: shared context (ADR-0021, section 18). A delegated answer
# that the harness put before a person as possible project knowledge is a
# ``knowledge.proposed`` record: the proposal, the task and agent that
# answered, the task and agent that asked, the tree, and a keyed digest of
# the text. One that was due and was not stored says so, with the reason.
# A person's decision about a proposal is a record of its own, in the write
# that makes it: accepting is the only way a model's text becomes knowledge.
# Never the text.
KNOWLEDGE_PROPOSED = "knowledge.proposed"
KNOWLEDGE_PROPOSAL_SKIPPED = "knowledge.proposal_skipped"
KNOWLEDGE_PROPOSAL_ACCEPTED = "knowledge.proposal_accepted"
KNOWLEDGE_PROPOSAL_REJECTED = "knowledge.proposal_rejected"
# v0.8 slice 8 (ADR-0024, decision 124): the store refused to accept a
# proposal under its write lock because of the four-eyes rule. Written in a
# write of its own after the refused one was undone, as ``forge.refused``
# is: the proposal, the tasks, the reason. Never the text.
KNOWLEDGE_PROPOSAL_REFUSED = "knowledge.proposal_refused"
# v0.7: Forge (ADR-0022, slice 1). Registering a repository and every move
# of an assignment is a person's decision, recorded in the write that makes
# it: names, IDs, a commit, counts, and keyed digests. Never a requirement's
# text and never a path. An approval the store refused under its write lock
# says so with a reason from a fixed set, after what it had written was
# undone.
FORGE_REPO_REGISTERED = "forge.repo.registered"
FORGE_REPO_REMOVED = "forge.repo.removed"
# A person marked a repository as the sandbox, or took the mark away
# (ADR-0022, decision 5 as decided on 2026-12-01: only the sandbox
# repository's text may be sent to a hosted model provider). The name,
# which of the two, and how it was confirmed.
FORGE_REPO_SANDBOX = "forge.repo.sandbox"
FORGE_ASSIGNMENT_CREATED = "forge.assignment.created"
FORGE_ASSIGNMENT_APPROVED = "forge.assignment.approved"
FORGE_ASSIGNMENT_CANCELLED = "forge.assignment.cancelled"
FORGE_REFUSED = "forge.refused"
# v0.7 slice 2: the change set. Every write of a file through the write
# tool is a record in the write that inserts its row: the assignment, the
# row's number, the hashes before and after, a size, and a keyed digest of
# the path (a path is a model's text). A patch file a person exported is a
# record too: how many files, and the SHA-256 of the patch. A call a file
# tool refused is a ``forge.refused`` record that names the tool and the
# reason, never the path.
FORGE_FILE_WRITTEN = "forge.file.written"
FORGE_PATCH_EXPORTED = "forge.patch.exported"
# Phase 1 (ADR-0029 and its amendment): what became of an interrupted write
# batch. ``forge.batch.reconciled``: recovery found every file of the batch
# untouched (``discarded``) or every file as intended (``recorded``, with a
# ``forge.file.written`` record each in the same write), and cleared it.
# ``forge.batch.abandoned``: a person, asked at a terminal, ended a batch
# recovery could not resolve. No file was touched by either. Both name the
# assignment and a count of files, never a path.
FORGE_BATCH_RECONCILED = "forge.batch.reconciled"
FORGE_BATCH_ABANDONED = "forge.batch.abandoned"
# v0.7 slice 3: the dry run. A stage's task is queued by the write that
# approves (the requirement's approval names it, and ``forge.plan.approved``
# does for the coder's). What the harness then works out from the stored row
# of a stage's task is a record each: the plan was stored for a person
# (``forge.plan.ready``, with a keyed digest of the plan and never its text),
# the coder's task completed (``forge.stage.completed``), a stage ended
# without what it was for (``forge.stage.failed``, with one word). And the
# check that lets a run write: the checkout was read again and is at the
# approved commit (``forge.base.checked``).
FORGE_PLAN_READY = "forge.plan.ready"
FORGE_PLAN_APPROVED = "forge.plan.approved"
FORGE_STAGE_COMPLETED = "forge.stage.completed"
FORGE_STAGE_FAILED = "forge.stage.failed"
FORGE_BASE_CHECKED = "forge.base.checked"
# v0.7 slice 4: the review. The harness queues the reviewer's task in the
# write that completes the working stage (``forge.review.queued``), or
# says why it did not (``forge.review.skipped``, with one word). Before a
# reviewing run the harness records what that run is shown, as counts and
# never as text or a path (``forge.review.shown``). The verdict the harness
# read from the reviewer's answer is ``forge.review.verdict``: the word,
# whether it could be read, whether the whole diff was shown. Never the
# reviewer's reason, which is a model's text. A review that ended without
# a verdict is ``forge.review.skipped`` too, and names its task.
FORGE_REVIEW_QUEUED = "forge.review.queued"
FORGE_REVIEW_SKIPPED = "forge.review.skipped"
FORGE_REVIEW_SHOWN = "forge.review.shown"
FORGE_REVIEW_VERDICT = "forge.review.verdict"
# v0.7 slice 5: the push (ADR-0022, sections 7, 11 and 20). GitHub is the
# first external system VANTHOR writes to, and a push the first audited
# action whose effect is outside the database. A person linked a GitHub
# repository to a registration, or took the link away
# (``forge.repo.github``: the names, and the NAME of the variable the token
# is read from, never a value). ``forge.push.started`` is the intent,
# written after a person's yes and **before the first request**: the
# assignment, the branch, the base commit, the number of files, the
# SHA-256 of the change set, the verdict word that was shown, a digest of
# what is sent. ``forge.pushed`` and ``forge.pr.opened`` are the outcome,
# in one write: the commit, and the pull request's number.
# ``forge.push.failed`` is an attempt that did not finish: one word for
# why and the step, never what GitHub answered. "Started and never
# recorded as pushed" is a state a person can see.
FORGE_REPO_GITHUB = "forge.repo.github"
FORGE_PUSH_STARTED = "forge.push.started"
FORGE_PUSH_FAILED = "forge.push.failed"
FORGE_PUSHED = "forge.pushed"
FORGE_PR_OPENED = "forge.pr.opened"
# v0.7 slice 6: CI results and fix rounds (ADR-0022, sections 6, 11 and
# 21). ``forge.checks.read``: a person typed ``forge sync`` and GitHub
# answered: the commit, one word for how its workflow runs had ended
# (``passed``, ``failed``, ``pending``, ``none``), counts, how the pull
# request and the branch were found, and a keyed digest of the failure
# text, never the text: it is output of code that ran elsewhere.
# ``forge.sync.failed``: a sync that read nothing it could record, with
# one word for why and the step, never what GitHub answered.
# ``forge.fix.queued``: a person started a fix round: its number, the
# commit CI failed on, and the coder's task.
FORGE_CHECKS_READ = "forge.checks.read"
FORGE_SYNC_FAILED = "forge.sync.failed"
FORGE_FIX_QUEUED = "forge.fix.queued"
# v0.8: the Claude Code coder bridge (ADR-0026, section 11). A coder's stage
# that is run by one process of the Claude Code CLI leaves two records.
# ``forge.coder_process.started``, written under the store's write lock
# before the process starts, in the write that counts the run against the
# user's limit per UTC day: the assignment, the task and its run, the
# model's name, how many files and bytes were copied into the working
# directory, and which run of the day it is. ``forge.coder_process.ended``:
# one word for how it ended, the CLI's version as its init event said it,
# the turns and token counts of its result event, how many files it changed,
# how many of those were written and refused, how many deletions were
# ignored, and how many names changed where the CLI must not write
# (``ended`` is then ``outside_write``). Never a path, the prompt or anything the process printed.
FORGE_CODER_STARTED = "forge.coder_process.started"
FORGE_CODER_ENDED = "forge.coder_process.ended"
# v0.8 slice 4: the assistant (ADR-0024, sections 14 and 19). A record
# holds counts, IDs, a kind and a keyed digest of a text, never the text:
# a fact, a summary and a handed-off objective are a person's or a model's
# words, and the log is forever. ``assistant.memory.forgotten`` is what is
# left of something that was deleted. ``assistant.dispatch.simulated``: a
# hand-off to an external kind of agent, which in v0.8 is recorded and
# nothing else (no process, no connection). ``workspace.local_only``: the
# mark of section 9.4 was set or cleared.
ASSISTANT_FACT_STORED = "assistant.fact.stored"
ASSISTANT_MEMORY_EDITED = "assistant.memory.edited"
ASSISTANT_MEMORY_PINNED = "assistant.memory.pinned"
ASSISTANT_MEMORY_FORGOTTEN = "assistant.memory.forgotten"
ASSISTANT_SUMMARY_STORED = "assistant.summary.stored"
ASSISTANT_TARGET_ALLOWED = "assistant.target.allowed"
ASSISTANT_TARGET_REMOVED = "assistant.target.removed"
ASSISTANT_HANDOFF = "assistant.handoff"
ASSISTANT_DISPATCH_SIMULATED = "assistant.dispatch.simulated"
WORKSPACE_LOCAL_ONLY = "workspace.local_only"
# v0.8 slice 8: workspaces as tenants (ADR-0024, section 9; 9.5 is what was built). A
# change of a workspace's members list or of its four-eyes rule is a
# person's decision, recorded in the write that makes it: the account, the
# role, what it was. ``role.refused``: a command was not started because the
# account that typed it has no role that may: the command's name (never its
# arguments), the role the account has, and what the command needs. A
# command that was allowed leaves no record of its own: every record it
# writes carries the role in the field ``actor_role``. ``audit.exported``:
# records were written to a file a person named: the first and last
# sequence number, the count, the head hash and the file's SHA-256, never
# the path. ``audit.retention``: how long records are meant to be kept was
# stated or withdrawn. It is a statement: nothing deletes a record.
# ``report.written``: a report of a task or an assignment was written to a
# file: which, the file's SHA-256, and whether it holds a model's answers.
MEMBERS_ADDED = "members.added"
MEMBERS_CHANGED = "members.changed"
MEMBERS_REMOVED = "members.removed"
MEMBERS_FOUR_EYES = "members.four_eyes"
ROLE_REFUSED = "role.refused"
AUDIT_EXPORTED = "audit.exported"
AUDIT_RETENTION = "audit.retention"
REPORT_WRITTEN = "report.written"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def canonical_json(value: object) -> str:
    """One spelling for one value: sorted keys, no spaces, ASCII only.

    NaN and the infinities are refused (``ValueError``). Python would write
    them as ``NaN`` and ``Infinity``, which are not JSON: another JSON reader
    could not parse what was hashed, let alone hash it the same way.
    """
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def arguments_digest(key: bytes, arguments: object) -> str:
    """HMAC-SHA256 of the canonical JSON of ``arguments``, as hexadecimal.

    What an audit record holds instead of a tool call's arguments. A plain
    SHA-256 would not keep the arguments out of the log when they are small:
    ``{"confirm": true}`` or a four-digit number can be found by hashing
    every candidate. With a random key, the digest says nothing to anyone
    who has the log and not the key. The key is not stored by this package:
    the caller is handed one (the CLI keeps it in a file beside the
    database, see ``vanthor.cli.audit_key``).

    Raises ``ValueError`` for a value with no canonical JSON (a NaN).
    """
    return hmac.new(key, canonical_json(arguments).encode("ascii"), hashlib.sha256).hexdigest()


class AuditEntry(_Frozen):
    """What a caller hands to the log. The log adds the rest."""

    type: str = Field(pattern=EVENT_TYPE_PATTERN, max_length=64)
    # Who caused it: ``os:<account>`` for a person at the command line,
    # ``runtime`` for a decision the policy made during a run. Recorded as
    # given. Nothing here verifies it.
    actor: str = Field(min_length=1, max_length=MAX_ACTOR_CHARS)
    execution_id: str = Field(default=NO_EXECUTION, max_length=64)
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("data")
    @classmethod
    def _small_json(cls, value: dict[str, Any]) -> dict[str, Any]:
        try:
            text = canonical_json(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("audit data must be plain JSON") from exc
        if len(text) > MAX_DATA_CHARS:
            raise ValueError(f"audit data must fit in {MAX_DATA_CHARS} characters of JSON")
        return value


class AuditRecord(_Frozen):
    """One stored record, with its place in the chain."""

    scope: Scope
    sequence: int = Field(ge=1)
    timestamp: datetime
    type: str
    actor: str
    execution_id: str
    data: dict[str, Any]
    previous_hash: str = Field(pattern=HASH_PATTERN)
    hash: str = Field(pattern=HASH_PATTERN)


class ChainStatus(_Frozen):
    """The result of checking one scope's chain."""

    ok: bool
    records: int = Field(ge=0)
    # The hash of the newest record (GENESIS_HASH for an empty log). Noting it
    # somewhere else is the only way to notice later that the end was cut off.
    head: str
    # The first record that doesn't fit, and what is wrong with it.
    broken_at: int | None = None
    problem: str | None = None


def record_hash(
    scope: Scope,
    *,
    sequence: int,
    timestamp: str,
    type_: str,
    actor: str,
    execution_id: str,
    data_json: str,
    previous_hash: str,
) -> str:
    """The hash of one record: SHA-256 over every field, as stored.

    The timestamp and the data are hashed as the exact strings that are
    stored, so checking never depends on how a later version formats a date
    or orders a dictionary. The fields go in as one JSON array, which keeps
    them apart: no choice of values can make two different records produce
    the same bytes.
    """
    material = canonical_json(
        [
            CHAIN_VERSION,
            scope.user_id,
            scope.workspace_id,
            sequence,
            timestamp,
            type_,
            actor,
            execution_id,
            data_json,
            previous_hash,
        ]
    )
    return hashlib.sha256(material.encode("ascii")).hexdigest()


def verify_chain(
    scope: Scope, rows: Sequence[tuple[int, str, str, str, str, str, str, str]]
) -> ChainStatus:
    """Check ``rows`` (in sequence order) as one scope's whole log.

    Each row is ``(sequence, timestamp, type, actor, execution_id, data_json,
    previous_hash, hash)`` exactly as stored.
    """
    previous = GENESIS_HASH
    for index, row in enumerate(rows, start=1):
        sequence, timestamp, type_, actor, execution_id, data_json, previous_hash, stored = row
        problem: str | None = None
        if sequence != index:
            problem = f"expected record {index} and found record {sequence}: a record is missing"
        elif previous_hash != previous:
            problem = "it does not follow the record before it"
        elif stored != record_hash(
            scope,
            sequence=sequence,
            timestamp=timestamp,
            type_=type_,
            actor=actor,
            execution_id=execution_id,
            data_json=data_json,
            previous_hash=previous_hash,
        ):
            problem = "its content does not match its hash: it was changed after it was written"
        if problem is not None:
            return ChainStatus(
                ok=False, records=len(rows), head=previous, broken_at=index, problem=problem
            )
        previous = stored
    return ChainStatus(ok=True, records=len(rows), head=previous)


@runtime_checkable
class AuditLog(Protocol):
    """An append-only, scoped, hash-chained record of security events.

    Every method raises :class:`~vanthor.core.errors.StorageError` when the
    storage itself fails.
    """

    def append(self, scope: Scope, entry: AuditEntry) -> AuditRecord:
        """Add one record to the end of the scope's log."""
        ...

    def list_records(
        self, scope: Scope, *, limit: int = 50, type_prefix: str | None = None
    ) -> tuple[AuditRecord, ...]:
        """The scope's newest ``limit`` records, oldest of them first.

        ``type_prefix`` keeps only the types that start with it (``policy.``).
        """
        ...

    def verify(self, scope: Scope) -> ChainStatus:
        """Recompute the scope's whole chain."""
        ...
