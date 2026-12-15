"""The SQLite side of Forge (ADR-0022, slices 1 to 5): migrations 15 to
19 in :mod:`vanthor.memory.sqlite`, in the file the agents and the audit
log are in.

Everything here is reached through a person's command (``cli/forge.py``)
or, since slice 3, through the one module the worker calls for a task it
claimed (``cli/forge_run.py``), and by nothing else: they are the only
modules that open this store. No tool approves, cancels, creates or reads
anything here. The one thing a tool is ever handed is
:class:`~vanthor.memory.forge.Changes`: a way to record one write of one
assignment (slice 2), which this store implements.

* **A stage's task is queued by the write that approves** (slice 3). The
  requirement's approval queues the planner's task, the plan's approval
  the coder's: the task, the stage's row, the new state and the audit
  record are one transaction, and a refusal undoes all of it. Nothing else
  queues a task for an assignment.
* **What ends a stage is read from the task's stored row**
  (:meth:`SQLiteForgeStore.settle_stage`), under the write lock: never a text a
  model wrote, and never an argument. A plan is the planner's answer as
  its task stored it, unchanged, or the stage fails.
* **The reviewer's task is queued by the write that completes the working
  stage** (slice 4, section 18), by the harness: for the agent the
  assignment names as reviewer, which is never the agent that planned or
  wrote the change, with a token chosen for that one check. Its verdict is
  read once, from the stored answer of its task, by the parser of every
  check (``memory.verification.parse_verdict``), and stored with the
  assignment. A review never holds an assignment back: whatever keeps it
  from giving a verdict ends in ``ready`` with no verdict and one word for
  why. A verdict moves nothing but that.
* **The cost limit is counted in the usage ledger** (section 18): a stage
  whose assignment has reached it does not follow the one before, and the
  assignment fails with ``cost_limit``.
* **Nothing is written before the checkout was read again**
  (:meth:`SQLiteForgeStore.check_base`): a write is refused until the
  working stage's row says the checkout was found at the approved commit.

* **Every change is one write with its audit record.** A registration, a
  new assignment, an approval, a cancellation: the row and the record are
  one transaction.
* **Approving is checked under the write lock.** The assignment is read
  again, its text is compared with the hash it was stored under and with
  the hash the person was shown, the registration is compared with the
  revision the person was shown, the agents are looked up, and the checkout
  must be free. Any of these failing undoes what the step wrote and leaves
  a ``forge.refused`` record with the reason, so a refused approval is
  visible in the log and not only on a terminal that scrolled away.
* **A requirement is written once.** One ``INSERT`` names the column, and
  no ``UPDATE`` does.
* **Nothing is deleted.** A repository is marked removed and an assignment
  cancelled: the audit records and other rows name them.
* **One assignment per checkout.** Checked here with a readable refusal,
  and held by SQLite itself (a unique index over the rows that hold a
  checkout), across workspaces. A checkout inside another one is the same
  directory for this: it is refused when it is registered, and looked for
  again, among every assignment that holds a checkout, when one is
  approved.
* **An approval names the agents as they were shown.** Their revisions
  are compared under the write lock, like the registration's.
* **Reading is separate from changing.** ``read_only=True`` is the store of
  a command that only looks: it creates and migrates nothing, and a
  database from before migration 15 has no repository and no assignment.
* **The change set is written once per write.** A durable batch intent
  survives rollback of the publication transaction (ADR-0029). Only
  verified files get committed change rows and audit records. Recovery
  can restore the ledger but never writes checkout bytes. No statement
  updates or deletes a change row.
* **A push is recorded before it is made** (slice 5, section 20).
  :meth:`SQLiteForgeStore.start_push` is the intent: under the write lock
  it reads the assignment (``ready``), the registration (the one that was
  approved, and marked as the sandbox), the linked GitHub repository (the
  one the person was shown) and a push that was started before, and
  writes the row with ``forge.push.started``. Only after it returns is
  anything sent. :meth:`SQLiteForgeStore.finish_push` records the outcome
  and moves the assignment to ``pushed`` in one write, and
  :meth:`SQLiteForgeStore.fail_push` an attempt that did not finish. **No
  column and no record holds a token**: the store is handed the name of a
  variable, and never a value.
* **One bad row stops nothing.** A list names a row that can't be read as
  not valid and goes on, and ``remove`` and ``cancel`` work by the name
  alone. That includes a cell whose bytes are not text: every column of
  text is selected as its bytes (``CAST(... AS BLOB)``) and decoded here,
  row by row, because SQLite's driver would otherwise fail the whole
  statement on the first such cell.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from vanthor.core.errors import AssignmentBudgetExceeded, StorageError
from vanthor.memory.agents import MAX_CHAIN_TASKS, AgentRecord, TaskRecord
from vanthor.memory.audit import (
    FORGE_ASSIGNMENT_APPROVED,
    FORGE_ASSIGNMENT_CANCELLED,
    FORGE_ASSIGNMENT_CREATED,
    FORGE_BASE_CHECKED,
    FORGE_BATCH_ABANDONED,
    FORGE_BATCH_RECONCILED,
    FORGE_CHECKS_READ,
    FORGE_CODER_ENDED,
    FORGE_CODER_STARTED,
    FORGE_FILE_WRITTEN,
    FORGE_FIX_QUEUED,
    FORGE_PATCH_EXPORTED,
    FORGE_PLAN_APPROVED,
    FORGE_PLAN_READY,
    FORGE_PR_OPENED,
    FORGE_PUSH_FAILED,
    FORGE_PUSH_STARTED,
    FORGE_PUSHED,
    FORGE_REFUSED,
    FORGE_REPO_GITHUB,
    FORGE_REPO_REGISTERED,
    FORGE_REPO_REMOVED,
    FORGE_REPO_SANDBOX,
    FORGE_REVIEW_QUEUED,
    FORGE_REVIEW_SHOWN,
    FORGE_REVIEW_SKIPPED,
    FORGE_REVIEW_VERDICT,
    FORGE_STAGE_COMPLETED,
    FORGE_STAGE_FAILED,
    FORGE_SYNC_FAILED,
    NO_EXECUTION,
    AuditEntry,
    arguments_digest,
    canonical_json,
)
from vanthor.memory.forge import (
    CHECK_OUTCOMES,
    FILE_TOOLS,
    GIT_SHA_PATTERN,
    LOG_WORDS,
    MAX_CODER_PROCESS_RUNS_PER_DAY,
    MAX_DRAFT_ASSIGNMENTS,
    MAX_FILE_BYTES,
    MAX_FIX_ROUNDS,
    MAX_PUSH_ATTEMPTS,
    MAX_WRITES,
    NO_VERDICT,
    NOT_FULLY_SHOWN,
    PUSH_FAILURES,
    REVIEW_OBJECTIVE,
    REVIEW_SKIPS,
    SANDBOX_CLEARED,
    STAGE_ROLE,
    TOOL_REFUSALS,
    TOOL_STAGES,
    WRITABLE_STATES,
    WRITE_TOOL,
    Approval,
    Assignment,
    AssignmentConfig,
    AssignmentStatus,
    Change,
    Checks,
    FileRefused,
    FixRound,
    ForgeRepo,
    InvalidRow,
    PendingWrite,
    Push,
    PushFailure,
    RefusalReason,
    Remote,
    RepoConfig,
    Review,
    ReviewSkip,
    Stage,
    StageFailure,
    StageName,
    ToolRefusal,
    WriteAnswer,
    fix_objective,
    may_move,
    paths_overlap,
    plan_hash,
    planning_objective,
    push_branch,
    requirement_hash,
    requirement_text,
    sandbox_withdrawn,
    why_not_failure,
    why_not_github,
    why_not_plan,
    why_not_requirement,
    why_not_title,
    why_not_token_variable,
    working_objective,
    write_refusal,
)
from vanthor.memory.knowledge import content_hash
from vanthor.memory.members import same_account
from vanthor.memory.sqlite import DEFAULT_BUSY_TIMEOUT_SECONDS, Connection, SQLiteDatabase
from vanthor.memory.sqlite_agents import (
    CHANGES_VERSION,
    CHECKS_VERSION,
    FORGE_VERSION,
    PUSH_VERSION,
    REVIEWS_VERSION,
    STAGE_REVISION_VERSION,
    STAGES_VERSION,
    _get_agent,
    _get_task,
    _held,
    _moment,
    _now,
    _optional_moment,
    _stamp,
    cancel_queued_task,
    chain_count,
    check_objective,
    insert_task,
    readable_version,
)
from vanthor.memory.sqlite_members import four_eyes
from vanthor.memory.sqlite_security import append_record
from vanthor.memory.sqlite_usage import assignment_charged, limit_reached
from vanthor.memory.store import IDENTIFIER_PATTERN, Scope
from vanthor.memory.verification import new_verdict_token, parse_verdict

MAX_LIST_LIMIT = 1000
_HASH = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(IDENTIFIER_PATTERN)
_ASSIGNMENT_ID = re.compile(r"fa_[0-9a-f]{12}")
# What a record names as a task: something with the shape of a name.
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SQL_TABLE_EXISTS = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"

# Text is selected as bytes and decoded by ``_cells``: see the module's
# last point.
_SQL_REPO_COLUMNS = (
    "CAST(name AS BLOB), CAST(status AS BLOB), CAST(path AS BLOB), CAST(config AS BLOB), "
    "CAST(revision AS BLOB), CAST(created_at AS BLOB), CAST(updated_at AS BLOB)"
)
_SQL_GET_REPO = (
    f"SELECT {_SQL_REPO_COLUMNS} FROM forge_repos "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND name = ?"
)
_SQL_LIST_REPOS = (
    f"SELECT {_SQL_REPO_COLUMNS} FROM forge_repos "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY name LIMIT ?"
)
# Whether a name is taken, and by what: nothing else of the row is read,
# so a row that can't be read can still be removed and registered again.
_SQL_REPO_STATUS = (
    "SELECT CAST(status AS BLOB) FROM forge_repos "
    "WHERE user_id = ? AND workspace_id = ? AND name = ?"
)
# Where the other registered repositories of the workspace are.
_SQL_REGISTERED_PATHS = (
    "SELECT CAST(path AS BLOB) FROM forge_repos "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'registered' AND name != ?"
)
_SQL_INSERT_REPO = (
    "INSERT INTO forge_repos "
    "(user_id, workspace_id, name, status, path, config, revision, created_at, updated_at) "
    "VALUES (?, ?, ?, 'registered', ?, ?, ?, ?, ?)"
)
# Registering a name again. It names ``removed`` itself: a registered
# repository is never rewritten in place.
_SQL_REGISTER_AGAIN = (
    "UPDATE forge_repos SET status = 'registered', path = ?, config = ?, revision = ?, "
    "updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND name = ? AND status = 'removed'"
)
# Setting or clearing the sandbox mark (decision 94). The one statement
# that rewrites the document of a registered repository, and it is handed
# the stored document with that one field changed. It leaves ``revision``
# alone on purpose: the mark is no part of what an approval's revision
# binds, and is read again before every run instead (decision 96).
_SQL_MARK_SANDBOX = (
    "UPDATE forge_repos SET config = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND name = ? AND status = 'registered'"
)
# The documents of the workspace's other registered repositories: at most
# one of them is the sandbox.
_SQL_REGISTERED_CONFIGS = (
    "SELECT CAST(name AS BLOB), CAST(config AS BLOB) FROM forge_repos "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'registered' AND name != ?"
)
_SQL_REMOVE_REPO = (
    "UPDATE forge_repos SET status = 'removed', revision = ?, updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND name = ? AND status != 'removed'"
)

_SQL_ASSIGNMENT_COLUMNS = (
    "CAST(id AS BLOB), CAST(repo AS BLOB), CAST(title AS BLOB), CAST(requirement AS BLOB), "
    "CAST(requirement_sha256 AS BLOB), CAST(status AS BLOB), CAST(config AS BLOB), "
    "CAST(approval AS BLOB), CAST(created_at AS BLOB), CAST(created_by AS BLOB), "
    "CAST(approved_at AS BLOB), CAST(approved_by AS BLOB), CAST(cancelled_at AS BLOB), "
    "CAST(cancelled_by AS BLOB)"
)
_SQL_GET_ASSIGNMENT = (
    f"SELECT {_SQL_ASSIGNMENT_COLUMNS} FROM forge_assignments "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# Newest first: what a person is working on is what they made last.
_SQL_LIST_ASSIGNMENTS = (
    f"SELECT {_SQL_ASSIGNMENT_COLUMNS} FROM forge_assignments "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? ORDER BY seq DESC LIMIT ?"
)
_SQL_LIST_ASSIGNMENTS_BY_STATUS = (
    f"SELECT {_SQL_ASSIGNMENT_COLUMNS} FROM forge_assignments "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND status = ? ORDER BY seq DESC LIMIT ?"
)
_SQL_COUNT_DRAFTS = (
    "SELECT COUNT(*) FROM forge_assignments "
    "WHERE user_id = ? AND workspace_id = ? AND status = 'draft'"
)
_SQL_NEXT_SEQ = (
    "SELECT COALESCE(MAX(seq), 0) + 1 FROM forge_assignments WHERE user_id = ? AND workspace_id = ?"
)
# The one statement that writes a requirement. It always writes a draft.
_SQL_INSERT_ASSIGNMENT = (
    "INSERT INTO forge_assignments "
    "(user_id, workspace_id, id, repo, title, requirement, requirement_sha256, status, config, "
    "created_at, created_by, seq) VALUES (?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?)"
)
# Every assignment that holds a checkout, with where, and whether it is of
# the workspace that asks. **The one statement here that is not scoped**,
# and on purpose: a directory on this machine is one directory whichever
# workspace registered it, and two assignments in it, or in one inside the
# other, are two agents in one place. Nothing of another workspace's row is
# shown: its ID is used only when the third column says it is ours. The
# states are those of ``memory.forge.FREE_OF_CHECKOUT`` (a test holds the
# two equal), and of the unique index of migration 15.
_SQL_HOLDERS = (
    "SELECT CAST(id AS BLOB), CAST(checkout AS BLOB), (user_id = ? AND workspace_id = ?) "
    "FROM forge_assignments "
    "WHERE checkout != '' AND status NOT IN ('draft', 'cancelled')"
)
# The one statement that approves. It names ``draft`` itself: an assignment
# is approved once, whatever the code around this checked.
_SQL_APPROVE = (
    "UPDATE forge_assignments SET status = 'approved', approval = ?, checkout = ?, "
    "approved_at = ?, approved_by = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'draft'"
)
_SQL_ASSIGNMENT_STATE = (
    "SELECT CAST(status AS BLOB), CAST(repo AS BLOB) FROM forge_assignments "
    "WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# ---------------------------------------------------------------- stages (slice 3)
# The statement that approves and starts: the same row, the same columns,
# and ``planning`` in place of ``approved``, because the planner's task is
# queued in the same write (decision 23). It names ``draft`` itself.
_SQL_APPROVE_AND_PLAN = (
    "UPDATE forge_assignments SET status = 'planning', approval = ?, checkout = ?, "
    "approved_at = ?, approved_by = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'draft'"
)
# Each move names the state it sets and the state it leaves. None is
# handed a state, and none touches another column.
_SQL_PLAN_READY = (
    "UPDATE forge_assignments SET status = 'plan_ready' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'planning'"
)
_SQL_START_WORKING = (
    "UPDATE forge_assignments SET status = 'working' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'plan_ready'"
)
_SQL_WORK_READY = (
    "UPDATE forge_assignments SET status = 'ready' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'working'"
)
_SQL_STAGE_FAILED = (
    "UPDATE forge_assignments SET status = 'failed' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? "
    "AND status IN ('planning', 'working', 'reviewing')"
)
# Slice 4. The coder's task completed and the reviewer's is queued in the
# same write. And the review is over, with a verdict or without one.
_SQL_START_REVIEW = (
    "UPDATE forge_assignments SET status = 'reviewing' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'working'"
)
_SQL_REVIEW_READY = (
    "UPDATE forge_assignments SET status = 'ready' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'reviewing'"
)
# The assignments a stage's task is open for. Only the ID and the state:
# a row that can't be read is still settled, or passed over, by itself.
_SQL_OPEN_ASSIGNMENTS = (
    "SELECT CAST(id AS BLOB), CAST(status AS BLOB) FROM forge_assignments "
    "WHERE user_id = ? AND workspace_id = ? "
    "AND status IN ('planning', 'working', 'reviewing') "
    "ORDER BY seq LIMIT ?"
)
_SQL_STAGE_COLUMNS = (
    "CAST(stage AS BLOB), CAST(task_id AS BLOB), CAST(plan AS BLOB), "
    "CAST(plan_sha256 AS BLOB), CAST(checked_at AS BLOB), CAST(created_at AS BLOB), "
    "CAST(checked_run AS BLOB)"
)
_SQL_GET_STAGE = (
    f"SELECT {_SQL_STAGE_COLUMNS} FROM forge_stages "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND stage = ?"
)
# Which assignment and stage a task was queued for. What the worker asks
# about a task it claimed: nothing else leads from a task to an assignment.
_SQL_STAGE_OF_TASK = (
    "SELECT CAST(assignment_id AS BLOB), CAST(stage AS BLOB) FROM forge_stages "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
)
# The revision of its agent a stage's task was queued for (ADR-0027): what
# the run of that task is compared with before anything of it starts.
_SQL_STAGE_REVISION = (
    "SELECT CAST(agent_revision AS BLOB) FROM forge_stages "
    "WHERE user_id = ? AND workspace_id = ? AND task_id = ?"
)
# The one statement that makes a stage: with the task queued for it.
_SQL_INSERT_STAGE = (
    "INSERT INTO forge_stages "
    "(user_id, workspace_id, assignment_id, stage, task_id, created_at, agent_revision) "
    "VALUES (?, ?, ?, ?, ?, ?, ?)"
)
# A plan is written once: the statement names the stage and that no plan
# is there yet.
_SQL_STORE_PLAN = (
    "UPDATE forge_stages SET plan = ?, plan_sha256 = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND stage = 'planning' "
    "AND plan IS NULL"
)
# That the checkout was found at the approved commit: when, written once.
_SQL_BASE_CHECKED = (
    "UPDATE forge_stages SET checked_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND stage = ? "
    "AND checked_at IS NULL"
)
# And for which run of the stage's task (review L1): a number that only
# grows. A tool reads and writes for the run it names and for no other.
_SQL_RUN_CHECKED = (
    "UPDATE forge_stages SET checked_run = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND stage = ? "
    "AND checked_run < ?"
)
# The planner's answer, read as bytes like every text a model could have
# written (review L7): one that is not UTF-8 fails its stage, and nothing
# decodes it leniently on the way to becoming a plan.
_SQL_TASK_ANSWER = (
    "SELECT CAST(result AS BLOB) FROM agent_tasks WHERE user_id = ? AND workspace_id = ? AND id = ?"
)
# ---------------------------------------------------------------- the review (slice 4)
_SQL_REVIEW_COLUMNS = (
    "CAST(reviewer AS BLOB), CAST(task_id AS BLOB), CAST(work_task_id AS BLOB), "
    "CAST(outcome AS BLOB), CAST(verdict AS BLOB), CAST(parsed AS BLOB), "
    "CAST(fully_shown AS BLOB), CAST(reason AS BLOB), CAST(why_none AS BLOB), "
    "CAST(detail AS BLOB), CAST(shown_run AS BLOB), CAST(shown_files AS BLOB), "
    "CAST(total_files AS BLOB), CAST(shown_chars AS BLOB), CAST(shown_sha256 AS BLOB), "
    "CAST(created_at AS BLOB), CAST(settled_at AS BLOB)"
)
_SQL_GET_REVIEW = (
    f"SELECT {_SQL_REVIEW_COLUMNS} FROM forge_reviews "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ?"
)
# The token a review's verdict line must carry, and the task it was chosen
# for. Selected by nothing else: no view of a review holds it.
_SQL_REVIEW_MARK = (
    "SELECT CAST(verdict_token AS BLOB), CAST(task_id AS BLOB) FROM forge_reviews "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ?"
)
# The one statement that makes a review: with the task queued for it and
# its token, or with no task and the word for why (``outcome`` 'none').
_SQL_INSERT_REVIEW = (
    "INSERT INTO forge_reviews "
    "(user_id, workspace_id, assignment_id, reviewer, task_id, work_task_id, verdict_token, "
    "outcome, why_none, created_at, settled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# What a reviewing run is shown, written before that run: counts and a
# hash. Only while the review is open.
_SQL_REVIEW_SHOWN = (
    "UPDATE forge_reviews SET shown_run = ?, shown_files = ?, total_files = ?, "
    "shown_chars = ?, shown_sha256 = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND outcome = ''"
)
# How a review ends. Each is written once: the statement names that no
# ending is there yet, and no statement changes one.
_SQL_REVIEW_VERDICT = (
    "UPDATE forge_reviews SET outcome = 'verdict', verdict = ?, parsed = ?, fully_shown = ?, "
    "reason = ?, settled_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND outcome = ''"
)
_SQL_REVIEW_NONE = (
    "UPDATE forge_reviews SET outcome = 'none', why_none = ?, detail = ?, settled_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND outcome = ''"
)
# How many random bytes the token of a stage's objective has: the token
# of a delegated request and of a check (ADR-0021).
_OBJECTIVE_TOKEN_BYTES = 8
# The states a record of a cancellation may name as the one that was left.
_STATES = frozenset(
    {
        *("draft", "approved", "planning", "plan_ready", "working", "reviewing", "ready"),
        *("pushed", "checks_failed", "checks_passed", "failed"),
    }
)
# The error code of a task whose run the ledger refused for its
# assignment's cost limit, and the prefix of every code of a stage's task
# that was claimed and not run (``cli/forge_run.NotRun``).
_COST_CODE = AssignmentBudgetExceeded.code
_REFUSED_PREFIX = "forge_"
_WORD = re.compile(r"[a-z_]{1,64}")

# Any state but the last one: cancelling only takes away. By the ID alone,
# so that a row that can't be read can still be cancelled.
_SQL_CANCEL = (
    "UPDATE forge_assignments SET status = 'cancelled', cancelled_at = ?, cancelled_by = ? "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status != 'cancelled'"
)

# ---------------------------------------------------------------- the change set
_SQL_CHANGE_COLUMNS = (
    "CAST(seq AS BLOB), CAST(path AS BLOB), CAST(before_sha256 AS BLOB), "
    "CAST(after_sha256 AS BLOB), CAST(after_bytes AS BLOB), CAST(original AS BLOB), "
    "CAST(task_id AS BLOB), CAST(execution_id AS BLOB), CAST(created_at AS BLOB)"
)
# The rows of one assignment, in the order they were written.
_SQL_LIST_CHANGES = (
    f"SELECT {_SQL_CHANGE_COLUMNS} FROM forge_changes "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? ORDER BY seq LIMIT ?"
)
# A non-empty intent blocks publication until reconciliation (ADR-0029).
_PARTIAL = (
    "partial or uncertain Forge write batch. Inspect the checkout, then run "
    "forge changes ID --reconcile. No files will be overwritten by recovery"
)
_INTENT_VERSION = 26
_SQL_INTENT = (
    "SELECT CAST(batch_id AS BLOB), CAST(writes AS BLOB) FROM forge_write_intents "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? "
    "AND (batch_id != '' OR writes != '')"
)
_SQL_BEGIN_INTENT = (
    "INSERT INTO forge_write_intents (user_id, workspace_id, assignment_id, batch_id, writes) "
    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, workspace_id, assignment_id) "
    "DO UPDATE SET batch_id = excluded.batch_id, writes = excluded.writes "
    "WHERE batch_id = '' AND writes = ''"
)
_SQL_END_INTENT = (
    "UPDATE forge_write_intents SET batch_id = '', writes = '' "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ?"
)


def _decode_batch(document: bytes) -> list[PendingWrite]:
    raw = json.loads(document)
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_WRITES:
        raise ValueError("invalid batch")
    return [PendingWrite.model_validate(item) for item in raw]


def _matches(item: PendingWrite | Change, data: bytes | None) -> bool:
    return (
        data is not None
        and len(data) == item.after_bytes
        and hashlib.sha256(data).hexdigest() == item.after_sha256
    )


def _original(item: PendingWrite, data: bytes | None) -> bool:
    return data == (None if item.before_text is None else item.before_text.encode("utf-8"))


# What the bounds are worked out from, under the write lock: no file's text.
_SQL_CHANGE_SIZES = (
    "SELECT CAST(seq AS BLOB), CAST(path AS BLOB), CAST(after_sha256 AS BLOB), "
    "CAST(after_bytes AS BLOB) FROM forge_changes "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? ORDER BY seq"
)
# The one statement that writes a row of the change set. No statement
# updates or deletes one.
_SQL_INSERT_CHANGE = (
    "INSERT INTO forge_changes "
    "(user_id, workspace_id, assignment_id, seq, path, before_sha256, after_sha256, "
    "after_bytes, original, task_id, execution_id, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# Who the audit log names for what a file tool did or was refused. The run
# is in the record's execution.
FORGE_ACTOR = "forge"
# What a ``forge.refused`` record may say was refused, beside a file
# tool's name: an approval of a requirement, of a plan, a run, an export.
_REFUSED_WHAT = frozenset({"approve", "plan", "run", "export", "push", "sync", "fix"})

# ---------------------------------------------------------------- the push (slice 5)
_SQL_REMOTE_COLUMNS = (
    "CAST(repo_revision AS BLOB), CAST(owner AS BLOB), CAST(name AS BLOB), "
    "CAST(token_env AS BLOB), CAST(status AS BLOB), CAST(created_at AS BLOB), "
    "CAST(updated_at AS BLOB)"
)
_SQL_GET_REMOTE = (
    f"SELECT {_SQL_REMOTE_COLUMNS} FROM forge_remotes "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND repo = ?"
)
# A link is always written as ``linked``. **No statement here has a column
# for a token**: ``token_env`` is the name of a variable.
_SQL_INSERT_REMOTE = (
    "INSERT INTO forge_remotes "
    "(user_id, workspace_id, repo, repo_revision, owner, name, token_env, status, created_at, "
    "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'linked', ?, ?)"
)
_SQL_LINK_AGAIN = (
    "UPDATE forge_remotes SET repo_revision = ?, owner = ?, name = ?, token_env = ?, "
    "status = 'linked', updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND repo = ?"
)
_SQL_UNLINK = (
    "UPDATE forge_remotes SET status = 'unlinked', updated_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND repo = ? AND status = 'linked'"
)
_SQL_PUSH_COLUMNS = (
    "CAST(status AS BLOB), CAST(remote AS BLOB), CAST(branch AS BLOB), "
    "CAST(base_commit AS BLOB), CAST(base_branch AS BLOB), CAST(patch_sha256 AS BLOB), "
    "CAST(files AS BLOB), CAST(verdict_shown AS BLOB), CAST(sent_sha256 AS BLOB), "
    "CAST(attempts AS BLOB), CAST(last_failure AS BLOB), CAST(commit_sha AS BLOB), "
    "CAST(pull_number AS BLOB), CAST(pull_draft AS BLOB), CAST(pull_opened AS BLOB), "
    "CAST(started_at AS BLOB), CAST(finished_at AS BLOB)"
)
_SQL_GET_PUSH = (
    f"SELECT {_SQL_PUSH_COLUMNS} FROM forge_pushes "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ?"
)
# The intent: always ``started``, with nothing of an outcome.
_SQL_INSERT_PUSH = (
    "INSERT INTO forge_pushes "
    "(user_id, workspace_id, assignment_id, status, remote, branch, base_commit, base_branch, "
    "patch_sha256, files, verdict_shown, sent_sha256, attempts, started_at) "
    "VALUES (?, ?, ?, 'started', ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)"
)
# A push that was started is started again: one more attempt, of the same
# thing. It changes no column that says what is pushed.
_SQL_PUSH_AGAIN = (
    "UPDATE forge_pushes SET attempts = attempts + 1, last_failure = '' "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND status = 'started'"
)
_SQL_PUSH_FAILED = (
    "UPDATE forge_pushes SET last_failure = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND status = 'started'"
)
# The outcome, written once: it names ``started`` itself.
_SQL_PUSH_DONE = (
    "UPDATE forge_pushes SET status = 'pushed', commit_sha = ?, pull_number = ?, "
    "pull_draft = ?, pull_opened = ?, last_failure = '', finished_at = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND status = 'started'"
)
# The one statement that says an assignment was pushed. It names the state
# it sets and the state it leaves, like every move.
_SQL_PUSHED = (
    "UPDATE forge_assignments SET status = 'pushed' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'ready'"
)
# The words a push's row may say were shown as the verdict (section 10,
# gate 3): the three of a check, and the two that are no verdict.
_VERDICT_WORDS = frozenset({"accepted", "rejected", "unsure", NO_VERDICT, NOT_FULLY_SHOWN})

# ---------------------------------------------------------------- CI and fix rounds (slice 6)
_SQL_CHECKS_COLUMNS = (
    "CAST(round AS BLOB), CAST(commit_sha AS BLOB), CAST(outcome AS BLOB), "
    "CAST(runs AS BLOB), CAST(failed_runs AS BLOB), CAST(pending_runs AS BLOB), "
    "CAST(failed_jobs AS BLOB), CAST(pull_state AS BLOB), CAST(branch_state AS BLOB), "
    "CAST(failure AS BLOB), CAST(failure_sha256 AS BLOB), CAST(log_word AS BLOB), "
    "CAST(reads AS BLOB), CAST(read_at AS BLOB)"
)
# What was last read about the commit pushed last: the newest round's row.
_SQL_GET_CHECKS = (
    f"SELECT {_SQL_CHECKS_COLUMNS} FROM forge_checks "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? ORDER BY round DESC LIMIT 1"
)
# One row per assignment and round. A later sync of the same round's
# commit rewrites what was read and counts the read.
_SQL_INSERT_CHECKS = (
    "INSERT INTO forge_checks "
    "(user_id, workspace_id, assignment_id, round, commit_sha, outcome, runs, failed_runs, "
    "pending_runs, failed_jobs, pull_state, branch_state, failure, failure_sha256, log_word, "
    "reads, read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?) "
    "ON CONFLICT (user_id, workspace_id, assignment_id, round) DO UPDATE SET "
    "commit_sha = excluded.commit_sha, outcome = excluded.outcome, runs = excluded.runs, "
    "failed_runs = excluded.failed_runs, pending_runs = excluded.pending_runs, "
    "failed_jobs = excluded.failed_jobs, pull_state = excluded.pull_state, "
    "branch_state = excluded.branch_state, failure = excluded.failure, "
    "failure_sha256 = excluded.failure_sha256, log_word = excluded.log_word, "
    "reads = forge_checks.reads + 1, read_at = excluded.read_at"
)
# What was read becomes the assignment's state. Each statement names the
# state it sets and the states it leaves: only the three a sync moves
# between, so an assignment that was cancelled or is in a fix round
# meanwhile is not touched.
_SQL_CHECKS_FAILED = (
    "UPDATE forge_assignments SET status = 'checks_failed' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status IN ('pushed', 'checks_passed')"
)
_SQL_CHECKS_PASSED = (
    "UPDATE forge_assignments SET status = 'checks_passed' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status IN ('pushed', 'checks_failed')"
)
_SQL_CHECKS_OPEN = (
    "UPDATE forge_assignments SET status = 'pushed' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? "
    "AND status IN ('checks_failed', 'checks_passed')"
)
_SQL_ROUND_COLUMNS = (
    "CAST(round AS BLOB), CAST(parent_commit AS BLOB), CAST(pull_number AS BLOB), "
    "CAST(failure_sha256 AS BLOB), CAST(task_id AS BLOB), CAST(pushed_commit AS BLOB), "
    "CAST(created_at AS BLOB), CAST(created_by AS BLOB)"
)
_SQL_LIST_ROUNDS = (
    f"SELECT {_SQL_ROUND_COLUMNS} FROM forge_rounds "  # noqa: S608 - constants only
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? ORDER BY round LIMIT ?"
)
# The one statement that makes a fix round: with the coder's task.
_SQL_INSERT_ROUND = (
    "INSERT INTO forge_rounds "
    "(user_id, workspace_id, assignment_id, round, parent_commit, pull_number, failure_sha256, "
    "task_id, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
# The commit a round's push made, written once.
_SQL_ROUND_PUSHED = (
    "UPDATE forge_rounds SET pushed_commit = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND round = ? "
    "AND pushed_commit = ''"
)
# The one move a fix round begins with. It names the state it leaves.
_SQL_FIX_WORKING = (
    "UPDATE forge_assignments SET status = 'working' "
    "WHERE user_id = ? AND workspace_id = ? AND id = ? AND status = 'checks_failed'"
)
# A fix round's stage is written into the row the first round made, with
# the new task and with nothing of the old run's look at the checkout:
# the new task's first run reads it again. Never the planning stage: a
# plan is written once.
_SQL_STAGE_AGAIN = (
    "UPDATE forge_stages SET task_id = ?, checked_at = NULL, checked_run = 0, "
    "created_at = ?, agent_revision = ? "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND stage = ? "
    "AND stage IN ('working', 'reviewing')"
)
# And its review into the review's row, every column: nothing of the
# earlier verdict stays. Not for the work task the row is already about.
_SQL_REVIEW_AGAIN = (
    "UPDATE forge_reviews SET reviewer = ?, task_id = ?, work_task_id = ?, verdict_token = ?, "
    "outcome = ?, why_none = ?, created_at = ?, settled_at = ?, shown_run = 0, "
    "shown_files = 0, total_files = 0, shown_chars = 0, shown_sha256 = '', verdict = '', "
    "parsed = 0, fully_shown = 0, reason = '', detail = '' "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND work_task_id != ?"
)
# The intent of a fix round's push: the row of the push before it, which
# names that push's commit, becomes ``started`` with what is sent now.
# The pull request's columns stay: it is the same pull request.
_SQL_PUSH_ROUND = (
    "UPDATE forge_pushes SET status = 'started', patch_sha256 = ?, files = ?, "
    "verdict_shown = ?, sent_sha256 = ?, attempts = 1, last_failure = '', commit_sha = '', "
    "started_at = ?, finished_at = NULL "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND status = 'pushed' "
    "AND commit_sha = ?"
)
# How many rows of the change set one task wrote.
_SQL_TASK_WROTE = (
    "SELECT COUNT(*) FROM forge_changes "
    "WHERE user_id = ? AND workspace_id = ? AND assignment_id = ? AND task_id = ?"
)
_CHECK_STATES = frozenset({"pushed", "checks_failed", "checks_passed"})
_PULL_STATES = frozenset({"open", "closed", "merged", "unknown"})
_BRANCH_STATES = frozenset({"same", "moved", "gone"})
_GIT_SHA = re.compile(GIT_SHA_PATTERN[1:-1])
_STEP = re.compile(r"[a-z_]{1,32}")
# The coder's process (ADR-0026): its runs of a UTC day are counted from the
# audit log, whose stamps are ISO texts in UTC and so compare as texts.
# **Per user, over all of the user's workspaces** ("Review fixes", L3): the
# subscription the runs spend is a person's, and a workspace is a name
# anybody can make another of.
_SQL_CODER_RUNS = (
    "SELECT COUNT(*) FROM audit_log WHERE user_id = ? AND type = ? AND created_at >= ?"
)
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_CLI_VERSION = re.compile(r"[0-9]{1,6}(\.[0-9]{1,6}){2}")


class ForgeRefused(StorageError):
    """The store would not approve an assignment. Nothing of the approval
    was written, and a ``forge.refused`` record says why."""

    def __init__(self, reason: RefusalReason, message: str) -> None:
        super().__init__(message)
        self.reason: RefusalReason = reason


def _held_to_four_eyes(
    connection: Connection, scope: Scope, assignment: Assignment, actor: str, does: str
) -> None:
    """The four-eyes rule at one of Forge's gates (ADR-0024, section 9.2):
    where a workspace has it on, the account that created an assignment is
    not the account that approves it, approves its plan, pushes it or starts
    a fix round for it. Compared here, under the write lock of the write
    that would approve, from the two recorded accounts. An assignment with
    no recorded creator compares with nobody."""
    if four_eyes(connection, scope) and same_account(actor, assignment.created_by):
        raise ForgeRefused(
            "four_eyes",
            f"assignment {assignment.id} was created by {assignment.created_by}, and this "
            f"workspace has the four-eyes rule on: another account {does}. Nothing was "
            "written",
        )


def plan_hmac(key: bytes, text: str) -> str:
    """What an audit record holds of a plan: an HMAC under the audit key.
    A plan is a model's text and never in the log, and its plain hash is
    the value that approves it."""
    return arguments_digest(key, {"forge_plan": text})


def failure_hmac(key: bytes, text: str) -> str:
    """What an audit record holds of what CI reported: an HMAC under the
    audit key. The text is output of code that ran elsewhere, and never
    in the log."""
    return arguments_digest(key, {"forge_ci_failure": text})


def requirement_hmac(key: bytes, text: str) -> str:
    """What an audit record holds of a requirement: an HMAC of the text
    under the audit key. A requirement is often a few sentences, and a plain
    hash of a few sentences can be guessed by hashing candidates (the
    reasoning of :func:`vanthor.memory.audit.arguments_digest`, which this
    is, with a name in front that keeps it apart from other digests)."""
    return arguments_digest(key, {"forge_requirement": text})


def path_hmac(key: bytes, path: str) -> str:
    """What an audit record holds of a path a model wrote: an HMAC under
    the audit key, with a name in front that keeps it apart from other
    digests. Whoever has the key can ask "was it this path?"."""
    return arguments_digest(key, {"forge_path": path})


def registration_hmac(key: bytes, path: str, config: RepoConfig) -> str:
    """What an audit record holds of a registration: an HMAC of where the
    checkout is and what may be done there. A path names a person's
    directories, so it is not in the log in the clear."""
    # Without the sandbox mark: the digest is of where the checkout is and
    # what may be done there, as it was before the mark existed, so a
    # record written by an older VANTHOR still recomputes, and marking a
    # repository does not change the digest of its registration.
    document = {"path": path, "config": config.model_dump(mode="json", exclude={"sandbox"})}
    return arguments_digest(key, {"forge_registration": canonical_json(document)})


def new_assignment_id() -> str:
    """``fa_`` and twelve random hexadecimal characters. The harness makes
    it: it becomes part of a branch name later, and no person and no model
    chooses that."""
    return f"fa_{secrets.token_hex(6)}"


class SQLiteForgeStore:
    """Registered repositories and assignments, in the SQLite file the
    agents are in.

    ``read_only=True`` is the store of a command that only looks: it creates
    and migrates nothing, and every method that changes something raises.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
        clock: Callable[[], datetime] = _now,
        id_factory: Callable[[], str] = new_assignment_id,
        read_only: bool = False,
        digest_key: bytes | None = None,
    ) -> None:
        self._database = SQLiteDatabase(
            path,
            busy_timeout_seconds=busy_timeout_seconds,
            label="forge database",
            read_only=read_only,
        )
        self._clock = clock
        self._new_id = id_factory
        # For the digest of a path in the record of a write: a tool that
        # is handed this store as its ``Changes`` hands over no key.
        self._digest_key = digest_key
        if not read_only:
            self._database.prepare()

    @property
    def path(self) -> Path:
        return self._database.path

    def _has_forge(self, connection: Connection) -> bool:
        return readable_version(self._database, connection) >= FORGE_VERSION

    # ================================================================ repositories
    def get_repo(self, scope: Scope, name: str) -> ForgeRepo | None:
        """One repository, registered or removed, or None. Raises
        :class:`StorageError` for a row that can't be read."""
        with self._database.transaction(write=False) as connection:
            if not self._has_forge(connection):
                return None
            return _get_repo(connection, scope, name)

    def list_repos(
        self, scope: Scope, *, limit: int = MAX_LIST_LIMIT
    ) -> tuple[ForgeRepo | InvalidRow, ...]:
        """Every stored repository of ``scope``, by name. A row that can't
        be read is listed as not valid: a row a person can't see is one
        they can't remove."""
        _check_limit(limit)
        with self._database.transaction(write=False) as connection:
            if not self._has_forge(connection):
                return ()
            rows = connection.execute(
                _SQL_LIST_REPOS, (scope.user_id, scope.workspace_id, limit)
            ).fetchall()
        return tuple(_stored_repo(scope, row) for row in rows)

    def register_repo(
        self,
        scope: Scope,
        name: str,
        *,
        path: str,
        config: RepoConfig,
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> ForgeRepo:
        """Store a registration, by a person's decision, with its record.

        A name that was removed can be registered again (the row is
        rewritten, with a new revision). A name that is registered is
        refused: ``remove`` first, so that changing where agents may write
        is two visible steps. Raises :class:`StorageError`.
        """
        if _NAME.fullmatch(name) is None:
            raise StorageError(
                "a repository's name must be 1 to 64 letters, digits, dots, dashes or "
                "underscores, and start with a letter or a digit"
            )
        if config.sandbox:
            # Decision 95. The mark is a consent of its own, about what a
            # checkout holds, with its own question and its own record.
            raise StorageError(
                "a registration does not mark a repository as the sandbox: `vanthor forge "
                f"repo sandbox {name}` does, once it is registered"
            )
        key = (scope.user_id, scope.workspace_id)
        document = config.model_dump_json()
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            existing = connection.execute(_SQL_REPO_STATUS, (*key, name)).fetchone()
            if existing is not None and _shown(existing[0]) != "removed":
                raise StorageError(
                    f"there already is a repository {name} for {scope}: `vanthor forge repo "
                    f"remove {name}` takes it away, and then it can be registered again"
                )
            for (other,) in connection.execute(_SQL_REGISTERED_PATHS, (*key, name)).fetchall():
                # A path that is not text is one no assignment can be
                # approved on: it is compared as far as it can be read.
                if paths_overlap(path, _shown(other)):
                    raise StorageError(
                        "that checkout is, is inside, or holds a checkout that is already "
                        "registered in this workspace under another name: one directory is "
                        "one repository, and a checkout inside another is not one of its own"
                    )
            for _role, agent in config.roles.named():
                if agent and _get_agent(connection, scope, agent) is None:
                    raise StorageError(f"there is no agent {agent} for {scope}")
            revision = uuid.uuid4().hex
            stamp = _stamp(now)
            if existing is None:
                connection.execute(
                    _SQL_INSERT_REPO, (*key, name, path, document, revision, stamp, stamp)
                )
            else:
                connection.execute(
                    _SQL_REGISTER_AGAIN, (path, document, revision, stamp, *key, name)
                )
            stored = _get_repo(connection, scope, name)
            if stored is None or stored.status != "registered":  # pragma: no cover
                raise StorageError(f"repository {name} disappeared while it was registered")
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REPO_REGISTERED,
                    actor=actor,
                    data={
                        "repo": name,
                        "again": existing is not None,
                        "writable": len(config.writable),
                        "protected_added": len(config.protected),
                        "unreadable": len(config.unreadable),
                        **_role_names(config.roles.named()),
                        "confirmation": confirmation,
                        **(
                            {}
                            if digest_key is None
                            else {
                                "registration_hmac_sha256": registration_hmac(
                                    digest_key, path, config
                                )
                            }
                        ),
                    },
                ),
                now,
            )
            return stored

    def remove_repo(self, scope: Scope, name: str, *, actor: str) -> bool:
        """Mark a repository as removed, by its name alone, with its record.
        False when there is nothing to change. The row stays: assignments
        and audit records name it. Raises :class:`StorageError` when there
        is no such repository.

        An assignment that was approved on it keeps what its approval
        copied. No draft of it can be approved until it is registered
        again.
        """
        key = (scope.user_id, scope.workspace_id, name)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            if connection.execute(_SQL_REPO_STATUS, key).fetchone() is None:
                raise StorageError(f"there is no repository {name} for {scope}")
            changed = connection.execute(
                _SQL_REMOVE_REPO, (uuid.uuid4().hex, _stamp(now), *key)
            ).rowcount
            if changed != 1:
                return False
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REPO_REMOVED,
                    actor=actor,
                    # The name was matched against a stored row, and may be
                    # one no command would have stored.
                    data={"repo": name if _NAME.fullmatch(name) else "(not a name)"},
                ),
                now,
            )
            return True

    def mark_sandbox(
        self,
        scope: Scope,
        name: str,
        *,
        sandbox: bool,
        actor: str,
        confirmation: str,
        expected_revision: str | None = None,
        digest_key: bytes | None = None,
    ) -> bool:
        """Mark a registered repository as the sandbox of its workspace, or
        take the mark away, by a person's decision and with its record.
        False when there is nothing to change. Raises :class:`StorageError`.

        The founder's answer to decision 5 of ADR-0022 (2026-12-01) is
        "yes, sandbox repo only": what an agent reads of a repository may
        be sent to a hosted model provider only if a person marked that
        repository as the sandbox. This is where the mark is written, and
        ``cli/forge.py`` is its one caller.

        * **Only a registered repository** can be marked, and the row must
          be one that can be read.
        * **At most one per workspace.** Marking a second is refused, and
          names the first: the mark is not moved silently.
        * **The revision stays.** Assignments that are under way are not
          refused as ``registration_changed`` by this. They do not need to
          be: every run asks :func:`vanthor.memory.forge.hosted_allowed`,
          with the row as it is then.
        * **Registering the name again does not bring it back**
          (:meth:`register_repo` writes a document without it).
        * **Setting the mark is consent to the registration that was
          shown, not to a name** (decision 99). ``expected_revision`` is
          the revision of the registration the person was shown, and it
          is compared under the write lock: a name that was removed and
          registered again in between, perhaps for another directory, is
          not marked. Setting without it is refused. Clearing needs none:
          it only narrows, whatever the name now stands for.
        * The record names the revision and, with ``digest_key``, the
          keyed digest of the registration, as ``forge.repo.registered``
          does: which registration was marked can be asked of the log.
        """
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            repo = _get_repo(connection, scope, name)
            if repo is None:
                raise StorageError(f"there is no repository {name} for {scope}")
            if repo.status != "registered":
                raise StorageError(
                    f"repository {name} is not registered (any more): only a registered "
                    "repository is, or stops being, the sandbox"
                )
            if repo.config.sandbox == sandbox:
                return False
            if sandbox:
                if expected_revision is None or repo.revision != expected_revision:
                    raise StorageError(
                        f"the registration of repository {name} is not the one that was "
                        "shown: nothing was marked. Look at it again"
                    )
                for other, document in connection.execute(
                    _SQL_REGISTERED_CONFIGS, (*key, name)
                ).fetchall():
                    try:
                        marked = RepoConfig.model_validate_json(_shown(document)).sandbox
                    except ValueError:
                        # A row that can't be read is no repository an
                        # assignment runs on, so it is no sandbox either.
                        continue
                    if marked:
                        raise StorageError(
                            f"repository {_shown(other)} is the sandbox of {scope}, and a "
                            "workspace has one: `vanthor forge repo sandbox "
                            f"{_shown(other)} --clear` takes its mark away first"
                        )
            document = repo.config.model_copy(update={"sandbox": sandbox}).model_dump_json()
            changed = connection.execute(
                _SQL_MARK_SANDBOX, (document, _stamp(now), *key, name)
            ).rowcount
            if changed != 1:  # pragma: no cover - it was registered under this write lock
                raise StorageError(f"repository {name} disappeared while it was marked")
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REPO_SANDBOX,
                    actor=actor,
                    data={
                        "repo": name,
                        "sandbox": sandbox,
                        "confirmation": confirmation,
                        "revision": repo.revision,
                        **(
                            {}
                            if digest_key is None
                            else {
                                "registration_hmac_sha256": registration_hmac(
                                    digest_key, repo.path, repo.config
                                )
                            }
                        ),
                    },
                ),
                now,
            )
            return True

    # ================================================================ the linked repository
    def get_remote(self, scope: Scope, name: str) -> Remote | None:
        """The GitHub repository linked to the repository ``name``, linked
        or not any more, or None. A database from before migration 19 has
        none. Raises :class:`StorageError` for a row that can't be read."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < PUSH_VERSION:
                return None
            return _get_remote(connection, scope, name)

    def link_github(
        self,
        scope: Scope,
        name: str,
        *,
        owner: str,
        github_name: str,
        token_env: str,
        expected_revision: str,
        actor: str,
        confirmation: str,
    ) -> Remote:
        """Link a GitHub repository to a registered repository, by a
        person's decision and with its record (``forge.repo.github``).
        ``cli/forge.py`` is the one caller.

        * **What is stored is a variable's name.** ``token_env`` is the
          name of the environment variable the token is read from, at the
          moment of a call, by the command a person types. This method is
          never handed a value, and no column could hold one.
        * **Consent to the registration that was shown**, like the sandbox
          mark (decision 99): ``expected_revision`` is compared under the
          write lock, and the link is of that revision. A name removed and
          registered again has no link.
        * **A link that stands is not rewritten.** Changing where a
          repository is pushed to is two visible steps: take the link away,
          then link again.

        Raises :class:`StorageError`.
        """
        problem = why_not_github(owner, github_name) or why_not_token_variable(token_env)
        if problem is not None:
            raise StorageError(f"nothing was linked: {problem}")
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            repo = _get_repo(connection, scope, name)
            if repo is None or repo.status != "registered":
                raise StorageError(
                    f"repository {name} is not registered (any more): only a registered "
                    "repository is linked to GitHub"
                )
            if repo.revision != expected_revision:
                raise StorageError(
                    f"the registration of repository {name} is not the one that was shown: "
                    "nothing was linked. Look at it again"
                )
            existing = _get_remote(connection, scope, name)
            if existing is not None and existing.linked_to(repo):
                raise StorageError(
                    f"repository {name} is linked to {existing.slug} already: `vanthor forge "
                    f"repo github {name} --clear` takes the link away first"
                )
            stamp = _stamp(now)
            if existing is None:
                connection.execute(
                    _SQL_INSERT_REMOTE,
                    (*key, name, repo.revision, owner, github_name, token_env, stamp, stamp),
                )
            else:
                connection.execute(
                    _SQL_LINK_AGAIN,
                    (repo.revision, owner, github_name, token_env, stamp, *key, name),
                )
            stored = _get_remote(connection, scope, name)
            if stored is None or not stored.linked_to(repo):  # pragma: no cover
                raise StorageError(f"the link of repository {name} could not be stored")
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REPO_GITHUB,
                    actor=actor,
                    data={
                        "repo": name,
                        "linked": True,
                        "github": stored.slug,
                        # A variable's name. Never a value.
                        "token_env": token_env,
                        "revision": repo.revision,
                        "confirmation": confirmation,
                    },
                ),
                now,
            )
            return stored

    def unlink_github(self, scope: Scope, name: str, *, actor: str) -> bool:
        """Take the link of ``name`` to a GitHub repository away, with its
        record. False when there is nothing to change. It only narrows, so
        it asks for no revision and no confirmation: nothing of this
        repository is pushed until a person links it again. By the name
        alone. Raises :class:`StorageError`."""
        key = (scope.user_id, scope.workspace_id, name)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            if connection.execute(_SQL_UNLINK, (_stamp(now), *key)).rowcount != 1:
                return False
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REPO_GITHUB,
                    actor=actor,
                    data={
                        "repo": name if _NAME.fullmatch(name) else "(not a name)",
                        "linked": False,
                        "confirmation": "not_asked",
                    },
                ),
                now,
            )
            return True

    # ================================================================ the push
    def get_push(self, scope: Scope, assignment_id: str) -> Push | None:
        """The push of an assignment, started or done, or None. A database
        from before migration 19 has none. Raises :class:`StorageError`
        for a row that can't be read."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < PUSH_VERSION:
                return None
            return _get_push(connection, scope, assignment_id)

    def start_push(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        shown: Remote,
        patch_sha256: str,
        sent_sha256: str,
        files: int,
        verdict_shown: str,
        actor: str,
        confirmation: str,
    ) -> Push:
        """Record that a person said yes to pushing an assignment's change
        set: the intent (``forge.push.started``), **before anything is
        sent to GitHub** (section 7, step 3). ``cli/forge.py`` is the one
        caller, after its question.

        Everything is read again under the write lock, and compared with
        what the person was shown:

        * the assignment is ``ready``, and was approved on a branch (a
          pull request needs one to be opened against);
        * its repository is registered, is the registration that was
          approved, and **is marked as the sandbox now** (decision 101:
          until decision 4 is answered, nothing else is pushed);
        * the GitHub repository linked to that registration is ``shown``:
          the same owner, name and variable;
        * a push that was started before is this push: the same
          repository, branch, base, patch and digest of what is sent. Then
          this is one more attempt of it, and the row says so.

        ``patch_sha256`` is the hash of the patch the command printed (or
        was held to with ``--sha256``), worked out from the bytes it is
        about to send; ``sent_sha256`` a digest of exactly that. The row
        keeps both.

        Raises :class:`ForgeRefused`: what the step wrote is undone and a
        ``forge.refused`` record names the reason. Raises
        :class:`StorageError` for an assignment that does not exist.
        """
        refusal: ForgeRefused | None = None
        started: Push | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            try:
                with self._database.step(connection):
                    started = self._start_push(
                        connection,
                        scope,
                        assignment_id,
                        shown=shown,
                        patch_sha256=patch_sha256,
                        sent_sha256=sent_sha256,
                        files=files,
                        verdict_shown=verdict_shown,
                        actor=actor,
                        confirmation=confirmation,
                        now=now,
                    )
            except ForgeRefused as exc:
                refusal = exc
            except StorageError as exc:
                refusal = ForgeRefused("failed", exc.message)
            if refusal is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    refusal.reason,
                    actor,
                    now,
                    what="push",
                )
        if refusal is not None or started is None:
            raise refusal or StorageError(f"the push of {assignment_id} was not started")
        return started

    def _start_push(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        *,
        shown: Remote,
        patch_sha256: str,
        sent_sha256: str,
        files: int,
        verdict_shown: str,
        actor: str,
        confirmation: str,
        now: datetime,
    ) -> Push:
        what = f"assignment {assignment_id}"
        key = (scope.user_id, scope.workspace_id, assignment_id)
        try:
            assignment = _existing(connection, scope, assignment_id)
            repo = _get_repo(connection, scope, assignment.repo)
            remote = _get_remote(connection, scope, assignment.repo)
            before = _get_push(connection, scope, assignment_id)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        # Who may, before what state it is in: a person the four-eyes rule
        # turns away is told that, and nothing about the assignment's
        # interrupted write (ADR-0029).
        _held_to_four_eyes(connection, scope, assignment, actor, "pushes it")
        if (
            readable_version(self._database, connection) >= _INTENT_VERSION
            and connection.execute(_SQL_INTENT, key).fetchone()
        ):
            raise ForgeRefused("invalid", _PARTIAL)
        approval = assignment.approval
        # Slice 6: a fix round that has not been pushed yet. Its push goes
        # on from the push before it, as one more commit on the branch.
        try:
            fix = _open_round(_rounds(connection, scope, assignment_id))
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        if assignment.status in _CHECK_STATES or (
            before is not None and before.status == "pushed" and fix is None
        ):
            raise ForgeRefused("already_pushed", f"{what} was pushed already: nothing was sent")
        if assignment.status != "ready" or not may_move(assignment.status, "pushed"):
            raise ForgeRefused(
                "not_ready",
                f"{what} is {assignment.status}, not ready: only a change set whose work and "
                "review are over is pushed",
            )
        if (
            approval is None
            or _GIT_SHA.fullmatch(approval.base_commit) is None
            or not approval.base_branch
            or _HASH.fullmatch(patch_sha256) is None
            or _HASH.fullmatch(sent_sha256) is None
            or verdict_shown not in _VERDICT_WORDS
            or files < 1
        ):
            raise ForgeRefused("invalid", f"{what} can't be pushed as it is stored")
        if repo is None or repo.status != "registered":
            raise ForgeRefused(
                "repo_removed", f"repository {assignment.repo} is not registered (any more)"
            )
        if repo.revision != approval.repo_revision:
            raise ForgeRefused(
                "registration_changed",
                f"repository {assignment.repo} was registered again since {what} was "
                "approved: it is another registration, and nothing of this one is pushed",
            )
        if not repo.config.sandbox:
            raise ForgeRefused(
                "not_sandbox",
                f"repository {assignment.repo} is not marked as the sandbox: until the "
                "founder decides whose identity pushes and which rule protects the base "
                "branch (ADR-0022, decision 4), only the sandbox repository is pushed",
            )
        if remote is None or not remote.linked_to(repo):
            raise ForgeRefused(
                "not_linked", f"no GitHub repository is linked to repository {assignment.repo}"
            )
        if (remote.owner, remote.name, remote.token_env) != (
            shown.owner,
            shown.name,
            shown.token_env,
        ):
            raise ForgeRefused(
                "link_changed",
                f"the GitHub repository linked to {assignment.repo} is not the one that was "
                "shown: nothing was sent. Look at it again",
            )
        branch = push_branch(assignment_id)
        if fix is not None and (
            before is None
            or (before.status == "pushed" and before.commit != fix.parent_commit)
            or before.pull_number != fix.pull_number
        ):
            raise ForgeRefused(
                "invalid",
                f"fix round {fix.round} of {what} does not follow the push that is stored: "
                "nothing was sent",
            )
        if before is not None and before.status == "pushed":
            # The first attempt of a fix round's push. To the same
            # repository, branch and base as the push before it, with
            # another patch: a commit that changes nothing is not made.
            if (before.remote, before.branch, before.base_commit, before.base_branch) != (
                remote.slug,
                branch,
                approval.base_commit,
                approval.base_branch,
            ):
                raise ForgeRefused(
                    "link_changed",
                    f"{what} was pushed to {before.remote}, and that is not where it would "
                    "be pushed now: nothing was sent",
                )
            if patch_sha256 == before.patch_sha256:
                raise ForgeRefused(
                    "nothing_new",
                    f"the change set of {what} is the one that is pushed already: its fix "
                    "round changed nothing, and nothing was sent",
                )
            moved = connection.execute(
                _SQL_PUSH_ROUND,
                (patch_sha256, files, verdict_shown, sent_sha256, _stamp(now), *key, before.commit),
            ).rowcount
            if moved != 1:  # pragma: no cover - read under this lock
                raise ForgeRefused("failed", f"the push of {what} could not be recorded")
        elif before is None:
            connection.execute(
                _SQL_INSERT_PUSH,
                (
                    *key,
                    remote.slug,
                    branch,
                    approval.base_commit,
                    approval.base_branch,
                    patch_sha256,
                    files,
                    verdict_shown,
                    sent_sha256,
                    _stamp(now),
                ),
            )
        else:
            same = (
                before.remote,
                before.branch,
                before.base_commit,
                before.base_branch,
                before.patch_sha256,
                before.sent_sha256,
            ) == (
                remote.slug,
                branch,
                approval.base_commit,
                approval.base_branch,
                patch_sha256,
                sent_sha256,
            )
            if not same:
                raise ForgeRefused(
                    "patch_changed",
                    f"a push of {what} was started before, to {before.remote}, and what "
                    "would be sent now is not what was started then: nothing was sent. A "
                    "push goes on only as it was begun",
                )
            if before.attempts >= MAX_PUSH_ATTEMPTS:
                raise ForgeRefused(
                    "too_many_attempts",
                    f"the push of {what} was started {before.attempts} times: nothing was "
                    "sent. `vanthor forge assign cancel` ends the assignment",
                )
            connection.execute(_SQL_PUSH_AGAIN, key)
        started = _get_push(connection, scope, assignment_id)
        if started is None or started.status != "started":  # pragma: no cover
            raise ForgeRefused("failed", f"the push of {what} could not be recorded")
        append_record(
            connection,
            scope,
            AuditEntry(
                type=FORGE_PUSH_STARTED,
                actor=actor,
                data={
                    "assignment": assignment_id,
                    "repo": assignment.repo,
                    "github": remote.slug,
                    "branch": branch,
                    "base_commit": approval.base_commit,
                    "base_branch": approval.base_branch,
                    "files": started.files,
                    "patch_sha256": started.patch_sha256,
                    "sent_sha256": started.sent_sha256,
                    "verdict_shown": started.verdict_shown,
                    "attempt": started.attempts,
                    "confirmation": confirmation,
                    **(
                        {}
                        if fix is None
                        else {"round": fix.round, "parent_commit": fix.parent_commit}
                    ),
                },
            ),
            now,
        )
        return started

    def fail_push(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        reason: PushFailure,
        step: str,
        http_status: int = 0,
        actor: str,
    ) -> None:
        """Record that an attempt of a push that was started did not
        finish (``forge.push.failed``): one word for why, which step, and
        the HTTP status if there was one. **Never what GitHub answered**:
        that is text from outside. The push stays ``started`` and the
        assignment ``ready``: ``forge push`` goes on from there. Changes
        nothing for a push that is not started."""
        if _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
            return
        # A word or a step that is not one of the harness's own is not
        # written as it was handed in, and the failure is still recorded
        # (review of slice 6, L4: as `fail_sync` does. A failure that
        # leaves no record is the worse of the two).
        if reason not in PUSH_FAILURES:
            reason = "invalid_response"
        if _STEP.fullmatch(step) is None:
            step = "unknown"
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            if connection.execute(_SQL_PUSH_FAILED, (reason, *key)).rowcount != 1:
                return
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_PUSH_FAILED,
                    actor=actor,
                    data={
                        "assignment": assignment_id,
                        "reason": reason,
                        "step": step,
                        **({"http_status": http_status} if 100 <= http_status <= 599 else {}),
                    },
                ),
                now,
            )

    def finish_push(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        commit: str,
        pull_number: int,
        pull_draft: bool,
        pull_opened: bool,
        actor: str,
    ) -> Push:
        """Record the outcome of a push that was started, and move the
        assignment from ``ready`` to ``pushed``, in one write with
        ``forge.pushed`` and ``forge.pr.opened``. ``cli/forge.py`` is the
        one caller, after GitHub answered. Raises :class:`StorageError`
        when there is no started push of an assignment that is ready:
        nothing is recorded as pushed that was not started."""
        if _GIT_SHA.fullmatch(commit) is None or not 0 < pull_number < 2**31:
            raise StorageError("a push is recorded with a commit and a pull request's number")
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            before = _get_push(connection, scope, assignment_id)
            if before is None or before.status != "started":
                raise StorageError(f"no push of assignment {assignment_id} was started")
            fix = _open_round(_rounds(connection, scope, assignment_id))
            if fix is not None and (
                pull_number != fix.pull_number
                or commit == fix.parent_commit
                or connection.execute(_SQL_ROUND_PUSHED, (commit, *key, fix.round)).rowcount != 1
            ):
                # A fix round's commit is on the pull request the first
                # push opened, and is not the commit it follows.
                raise StorageError(
                    f"what was pushed is not fix round {fix.round} of assignment "
                    f"{assignment_id}: its push was not recorded as done"
                )
            done = connection.execute(
                _SQL_PUSH_DONE,
                (commit, pull_number, int(pull_draft), int(pull_opened), _stamp(now), *key),
            ).rowcount
            moved = connection.execute(_SQL_PUSHED, key).rowcount
            if done != 1 or moved != 1:
                # Raising undoes both: a push is not recorded as done for
                # an assignment that is not ready any more (cancelled
                # while the calls were under way).
                raise StorageError(
                    f"assignment {assignment_id} is not ready any more: its push was not "
                    "recorded as done"
                )
            stored = _get_push(connection, scope, assignment_id)
            if stored is None:  # pragma: no cover - written under this lock
                raise StorageError(f"the push of assignment {assignment_id} disappeared")
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_PUSHED,
                    actor=actor,
                    data={
                        "assignment": assignment_id,
                        "github": stored.remote,
                        "branch": stored.branch,
                        "commit": commit,
                        "base_commit": stored.base_commit,
                        "files": stored.files,
                        "patch_sha256": stored.patch_sha256,
                        "sent_sha256": stored.sent_sha256,
                        "verdict_shown": stored.verdict_shown,
                        "attempts": stored.attempts,
                        **(
                            {}
                            if fix is None
                            else {"round": fix.round, "parent_commit": fix.parent_commit}
                        ),
                    },
                ),
                now,
            )
            if fix is not None:
                # No pull request was opened: the commit is on the one
                # the first push opened.
                return stored
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_PR_OPENED,
                    actor=actor,
                    data={
                        "assignment": assignment_id,
                        "github": stored.remote,
                        "number": pull_number,
                        "draft": pull_draft,
                        # True: VANTHOR's, opened by this attempt or found
                        # as the draft an earlier attempt opened (same
                        # title and body). False: someone else's.
                        "opened": pull_opened,
                    },
                ),
                now,
            )
            return stored

    # ================================================================ CI results and fix rounds
    def get_checks(self, scope: Scope, assignment_id: str) -> Checks | None:
        """What ``forge sync`` last read about the newest round of an
        assignment that has such a row, or None. A database from before
        migration 20 has none. Raises :class:`StorageError` for a row
        that can't be read. **Whether it is about the commit that is
        pushed now is the caller's to compare** (``commit``): after a fix
        round's push and before the next sync it is not."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < CHECKS_VERSION:
                return None
            return _get_checks(connection, scope, assignment_id)

    def list_rounds(self, scope: Scope, assignment_id: str) -> tuple[FixRound, ...]:
        """The fix rounds of an assignment, oldest first. Raises
        :class:`StorageError` for a row that can't be read."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < CHECKS_VERSION:
                return ()
            return _rounds(connection, scope, assignment_id)

    def record_checks(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        commit: str,
        outcome: str,
        runs: int,
        failed_runs: int,
        pending_runs: int,
        failed_jobs: int,
        pull_state: str,
        branch_state: str,
        failure: str = "",
        log_word: str = "",
        actor: str,
        digest_key: bytes | None = None,
    ) -> Checks:
        """Record what a person's ``forge sync`` read about the pushed
        commit of an assignment (``forge.checks.read``), and move the
        assignment to the state that says it: ``checks_failed``,
        ``checks_passed``, or ``pushed`` for results that are not all in
        or not there. One write. ``cli/forge.py`` is the one caller,
        after GitHub answered.

        Every argument but ``failure`` is a number or a word of a fixed
        set, and is refused otherwise. ``failure`` is **text from
        outside**, cleaned and cut by the caller; the store holds it to
        plain ASCII of at most 8,000 characters and stores it only with
        ``failed``. The audit record has its length and a keyed digest,
        never the text.

        Under the write lock the assignment must be in one of the three
        states a sync moves between, with a push that is recorded as done
        **for this commit**: a result is never stored for a commit that
        is not the one pushed last. Raises :class:`ForgeRefused` (with a
        ``forge.refused`` record), or :class:`StorageError` for an
        assignment that does not exist or an argument that is not valid.
        """
        if (
            _GIT_SHA.fullmatch(commit) is None
            or outcome not in CHECK_OUTCOMES
            or pull_state not in _PULL_STATES
            or branch_state not in _BRANCH_STATES
            or log_word not in LOG_WORDS
            or any(type(n) is not int for n in (runs, failed_runs, pending_runs, failed_jobs))
            or min(runs, failed_runs, pending_runs, failed_jobs) < 0
            or max(runs, failed_runs, pending_runs, failed_jobs) >= 2**31
        ):
            raise StorageError("a CI result is recorded with a commit, words and counts")
        if outcome != "failed":
            failure = ""
        elif not failure:
            # A failure a person can't be shown can't be approved for a
            # fix round: the caller always has at least the names.
            raise StorageError("a failed CI result is recorded with what CI reported")
        problem = why_not_failure(failure)
        if problem is not None:
            raise StorageError(f"what CI reported {problem}: it was not stored")
        key = (scope.user_id, scope.workspace_id, assignment_id)
        refusal: ForgeRefused | None = None
        stored: Checks | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            what = f"assignment {assignment_id}"
            try:
                with self._database.step(connection):
                    try:
                        status = _shown(state[0])
                        push = _get_push(connection, scope, assignment_id)
                        rounds = _rounds(connection, scope, assignment_id)
                    except StorageError as exc:
                        raise ForgeRefused("invalid", exc.message) from exc
                    if (
                        status not in _CHECK_STATES
                        or push is None
                        or push.status != "pushed"
                        or _open_round(rounds) is not None
                    ):
                        raise ForgeRefused(
                            "not_pushed",
                            f"{what} is {status}: there is no pushed commit of it whose CI "
                            "result could be recorded",
                        )
                    if push.commit != commit:
                        raise ForgeRefused(
                            "commit_changed",
                            f"what was read is about commit {commit[:12]}, and that is not "
                            f"the commit of {what} that is pushed now: nothing was recorded",
                        )
                    digest = content_hash(failure) if failure else ""
                    connection.execute(
                        _SQL_INSERT_CHECKS,
                        (
                            *key,
                            len(rounds),
                            commit,
                            outcome,
                            runs,
                            failed_runs,
                            pending_runs,
                            failed_jobs,
                            pull_state,
                            branch_state,
                            failure,
                            digest,
                            log_word,
                            _stamp(now),
                        ),
                    )
                    if outcome == "failed":
                        connection.execute(_SQL_CHECKS_FAILED, key)
                    elif outcome == "passed":
                        connection.execute(_SQL_CHECKS_PASSED, key)
                    else:
                        connection.execute(_SQL_CHECKS_OPEN, key)
                    stored = _get_checks(connection, scope, assignment_id)
                    if stored is None or stored.commit != commit:  # pragma: no cover
                        raise ForgeRefused("failed", f"the CI result of {what} was not stored")
                    append_record(
                        connection,
                        scope,
                        AuditEntry(
                            type=FORGE_CHECKS_READ,
                            actor=actor,
                            data={
                                "assignment": assignment_id,
                                "github": push.remote,
                                "commit": commit,
                                "round": stored.round,
                                "outcome": outcome,
                                "runs": runs,
                                "failed_runs": failed_runs,
                                "pending_runs": pending_runs,
                                "failed_jobs": failed_jobs,
                                "pull_request": push.pull_number,
                                "pull_state": pull_state,
                                "branch_state": branch_state,
                                "log": log_word or "not_asked",
                                "failure_chars": len(failure),
                                **(
                                    {}
                                    if digest_key is None or not failure
                                    else {"failure_hmac_sha256": failure_hmac(digest_key, failure)}
                                ),
                            },
                        ),
                        now,
                    )
            except ForgeRefused as exc:
                refusal = exc
            except StorageError as exc:
                refusal = ForgeRefused("failed", exc.message)
            if refusal is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    refusal.reason,
                    actor,
                    now,
                    what="sync",
                )
        if refusal is not None or stored is None:
            raise refusal or StorageError(f"the CI result of {assignment_id} was not stored")
        return stored

    def fail_sync(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        reason: str,
        step: str,
        http_status: int = 0,
        actor: str,
    ) -> None:
        """Record that a ``forge sync`` contacted GitHub and read nothing
        it could record (``forge.sync.failed``): one word for why, which
        step, and the HTTP status if there was one. **Never what GitHub
        answered.** Changes no row: the assignment and what was read
        before stay as they are."""
        if _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
            return
        # A word or a step that is not one of the harness's own is not
        # written as it was handed in, and the failure is still recorded.
        if reason not in PUSH_FAILURES:
            reason = "invalid_response"
        if _STEP.fullmatch(step) is None:
            step = "unknown"
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            if connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone() is None:
                return
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_SYNC_FAILED,
                    actor=actor,
                    data={
                        "assignment": assignment_id,
                        "reason": reason,
                        "step": step,
                        **({"http_status": http_status} if 100 <= http_status <= 599 else {}),
                    },
                ),
                now,
            )

    def start_fix(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        expected_failure_sha256: str,
        expected_coder_revision: str,
        base_commit: str,
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> tuple[Assignment, FixRound]:
        """Start a fix round of an assignment whose CI failed, by a
        person's decision (gate 3b, ADR-0022 section 21): queue one more
        task for the coder, with what CI reported as data.

        ``expected_failure_sha256`` is the SHA-256 of the failure text the
        person was shown, ``expected_coder_revision`` the coder as it was
        printed, ``base_commit`` what the command read from the checkout
        after the answer. Under the write lock:

        * the assignment is ``checks_failed``, and the stored CI result
          is ``failed``, has a text, and is about **the commit that is
          pushed now**;
        * that text has its stored hash and the hash that was shown (a
          later sync replaces it, and a yes to an older text starts
          nothing);
        * fewer fix rounds were started than the approval's bound, which
          is at most :data:`~vanthor.memory.forge.MAX_FIX_ROUNDS`;
        * the registration is the one that was approved and is still
          marked as the sandbox, the coder exists, is enabled and is as
          it was shown, the checkout is at the approved commit, and the
          cost limit is not reached.

        Then the round's row, the coder's task, the working stage's row
        (written over with the new task), the state ``working`` and
        ``forge.fix.queued`` are one step. Raises :class:`ForgeRefused`
        when a check fails: the step is undone and a ``forge.refused``
        record says why. Raises :class:`StorageError` for an assignment
        that does not exist.
        """
        refusal: ForgeRefused | None = None
        started: tuple[Assignment, FixRound] | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            try:
                with self._database.step(connection):
                    started = self._start_fix(
                        connection,
                        scope,
                        assignment_id,
                        expected_failure_sha256=expected_failure_sha256,
                        expected_coder_revision=expected_coder_revision,
                        base_commit=base_commit,
                        actor=actor,
                        confirmation=confirmation,
                        digest_key=digest_key,
                        now=now,
                    )
            except ForgeRefused as exc:
                refusal = exc
            except StorageError as exc:
                refusal = ForgeRefused("failed", exc.message)
            if refusal is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    refusal.reason,
                    actor,
                    now,
                    what="fix",
                )
        if refusal is not None or started is None:
            raise refusal or StorageError(f"no fix round of {assignment_id} was started")
        return started

    def _start_fix(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        *,
        expected_failure_sha256: str,
        expected_coder_revision: str,
        base_commit: str,
        actor: str,
        confirmation: str,
        digest_key: bytes | None,
        now: datetime,
    ) -> tuple[Assignment, FixRound]:
        what = f"assignment {assignment_id}"
        nothing = "no fix round was started and nothing is written"
        try:
            assignment = _existing(connection, scope, assignment_id)
            push = _get_push(connection, scope, assignment_id)
            checks = _get_checks(connection, scope, assignment_id)
            rounds = _rounds(connection, scope, assignment_id)
            repo = _get_repo(connection, scope, assignment.repo)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        _held_to_four_eyes(connection, scope, assignment, actor, "starts a fix round for it")
        approval = assignment.approval
        if (
            assignment.status != "checks_failed"
            or not may_move(assignment.status, "working")
            or approval is None
            or push is None
            or push.status != "pushed"
            or checks is None
            or checks.outcome != "failed"
            or not checks.failure
            or checks.commit != push.commit
            or checks.round != len(rounds)
            or _open_round(rounds) is not None
        ):
            raise ForgeRefused(
                "no_failure",
                f"{what} is {assignment.status}: a fix round follows a `forge sync` that "
                f"read a failed CI result for the commit that is pushed. {nothing}",
            )
        if checks.pull_state != "open" or checks.branch_state != "same":
            raise ForgeRefused(
                "pull_changed",
                f"when the CI of {what} was read, its pull request was not open or its "
                f"branch was not at the pushed commit: {nothing}. A fix round's commit "
                "could not be added there",
            )
        if (
            _HASH.fullmatch(expected_failure_sha256) is None
            or expected_failure_sha256 != checks.failure_sha256
        ):
            raise ForgeRefused(
                "failure_changed",
                f"what CI reported for {what} is not the text that was shown (another "
                f"sha256): {nothing}. Look at it again",
            )
        number = len(rounds) + 1
        if number > min(approval.narrowed().max_fix_rounds, MAX_FIX_ROUNDS):
            raise ForgeRefused(
                "too_many_rounds",
                f"{what} has had its {len(rounds)} fix round(s): {nothing}. A person takes "
                "the pull request from here, on GitHub",
            )
        if repo is None or repo.status != "registered":
            raise ForgeRefused(
                "repo_removed",
                f"repository {assignment.repo} is not registered (any more): {nothing}",
            )
        if repo.revision != approval.repo_revision or repo.path != approval.checkout:
            raise ForgeRefused(
                "registration_changed",
                f"the registration of repository {repo.name} is not the one {what} was "
                f"approved with: {nothing}",
            )
        if not repo.config.sandbox:
            # Decision 101: what a fix round writes is for a push, and only
            # the sandbox is pushed from. The failure text came from there.
            raise ForgeRefused(
                "not_sandbox",
                f"repository {assignment.repo} is not marked as the sandbox: {nothing}",
            )
        coder_name = assignment.config.roles.coder
        try:
            coder = _get_agent(connection, scope, coder_name)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        if coder is None or coder.status != "enabled":
            raise ForgeRefused(
                "agent_unavailable",
                f"agent {coder_name} (the coder of {what}) "
                + ("does not exist" if coder is None else "is disabled")
                + f": {nothing}",
            )
        if coder.revision != expected_coder_revision:
            raise ForgeRefused(
                "agents_changed",
                f"agent {coder_name} (the coder of {what}) was changed since it was shown: "
                f"{nothing}. Look at it again",
            )
        if base_commit != approval.base_commit:
            raise ForgeRefused(
                "checkout_moved",
                f"the checkout of repository {repo.name} is not at commit "
                f"{approval.base_commit[:12]}, which {what} was approved at: {nothing}",
            )
        if _limit_reached(connection, scope, assignment_id):
            raise ForgeRefused(
                "cost_limit",
                f"the cost limit of {what} is reached by what its runs have cost so far: {nothing}",
            )
        key = (scope.user_id, scope.workspace_id, assignment_id)
        if connection.execute(_SQL_FIX_WORKING, key).rowcount != 1:  # pragma: no cover
            raise ForgeRefused("no_failure", f"{what} is not waiting for a fix round")
        working = _existing(connection, scope, assignment_id)
        task_id = _queue_stage(
            connection,
            scope,
            working,
            "working",
            coder,
            fix_objective(
                working, checks.failure, number, secrets.token_hex(_OBJECTIVE_TOKEN_BYTES)
            ),
            actor,
            now,
            again=True,
        )
        connection.execute(
            _SQL_INSERT_ROUND,
            (
                *key,
                number,
                push.commit,
                push.pull_number,
                checks.failure_sha256,
                task_id,
                _stamp(now),
                actor,
            ),
        )
        found = _rounds(connection, scope, assignment_id)
        if len(found) != number:  # pragma: no cover - written under this lock
            raise ForgeRefused("failed", f"the fix round of {what} could not be recorded")
        append_record(
            connection,
            scope,
            AuditEntry(
                type=FORGE_FIX_QUEUED,
                actor=actor,
                data={
                    "assignment": assignment_id,
                    "repo": assignment.repo,
                    "round": number,
                    "commit": push.commit,
                    "pull_request": push.pull_number,
                    "task": task_id,
                    "coder": coder.id,
                    "failure_chars": len(checks.failure),
                    "confirmation": confirmation,
                    **(
                        {}
                        if digest_key is None
                        else {"failure_hmac_sha256": failure_hmac(digest_key, checks.failure)}
                    ),
                },
            ),
            now,
        )
        return working, found[-1]

    # ================================================================ assignments
    def get_assignment(self, scope: Scope, assignment_id: str) -> Assignment | None:
        """One assignment, or None. Raises :class:`StorageError` for a row
        that can't be read: whoever asks is about to show or decide it."""
        with self._database.transaction(write=False) as connection:
            if not self._has_forge(connection):
                return None
            return _get_assignment(connection, scope, assignment_id)

    def list_assignments(
        self, scope: Scope, *, status: AssignmentStatus | None = None, limit: int = 100
    ) -> tuple[Assignment | InvalidRow, ...]:
        """The assignments of ``scope``, newest first. A row that can't be
        read is listed as not valid, and does not hide the others."""
        _check_limit(limit)
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=False) as connection:
            if not self._has_forge(connection):
                return ()
            rows = (
                connection.execute(_SQL_LIST_ASSIGNMENTS, (*key, limit)).fetchall()
                if status is None
                else connection.execute(
                    _SQL_LIST_ASSIGNMENTS_BY_STATUS, (*key, status, limit)
                ).fetchall()
            )
        return tuple(_stored_assignment(scope, row) for row in rows)

    def create_assignment(
        self,
        scope: Scope,
        *,
        repo: str,
        title: str,
        requirement: str,
        config: AssignmentConfig,
        actor: str,
        digest_key: bytes | None = None,
    ) -> Assignment:
        """Store a draft, with its record. A draft authorizes nothing.

        ``requirement`` must already be in the form it is stored in
        (:func:`~vanthor.memory.forge.requirement_text`): the store changes
        no character of it, so the hash of what a person later reads is
        the hash of what they wrote. Roles the assignment does not name are
        the repository's. Raises :class:`StorageError`.
        """
        problem = why_not_title(title)
        if problem is not None:
            raise StorageError(f"the title {problem}")
        problem = why_not_requirement(requirement)
        if problem is None and requirement_text(requirement) != requirement:
            problem = "is not in the form a requirement is stored in"
        if problem is not None:
            raise StorageError(f"the requirement {problem}")
        key = (scope.user_id, scope.workspace_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            registered = _get_repo(connection, scope, repo)
            if registered is None or registered.status != "registered":
                raise StorageError(f"there is no registered repository {repo} for {scope}")
            (drafts,) = connection.execute(_SQL_COUNT_DRAFTS, key).fetchone()
            if int(drafts) >= MAX_DRAFT_ASSIGNMENTS:
                raise StorageError(
                    f"{MAX_DRAFT_ASSIGNMENTS} assignments of {scope} are drafts already: "
                    "approve or cancel some first"
                )
            stored_config = AssignmentConfig(
                roles=config.roles.over(registered.config.roles), cost_limit=config.cost_limit
            )
            for _role, agent in stored_config.roles.named():
                if agent and _get_agent(connection, scope, agent) is None:
                    raise StorageError(f"there is no agent {agent} for {scope}")
            assignment_id = self._new_id()
            if _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError("an assignment's ID was not made in the form of one")
            (seq,) = connection.execute(_SQL_NEXT_SEQ, key).fetchone()
            connection.execute(
                _SQL_INSERT_ASSIGNMENT,
                (
                    *key,
                    assignment_id,
                    repo,
                    title,
                    requirement,
                    requirement_hash(requirement),
                    stored_config.model_dump_json(),
                    _stamp(now),
                    actor,
                    seq,
                ),
            )
            created = _existing(connection, scope, assignment_id)
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_ASSIGNMENT_CREATED,
                    actor=actor,
                    data={
                        **_provenance(created),
                        "chars": len(requirement),
                        **_requirement_digest(digest_key, requirement),
                    },
                ),
                now,
            )
            return created

    def approve(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        expected_hash: str,
        expected_repo_revision: str,
        expected_agent_revisions: Mapping[str, str],
        base_commit: str,
        base_branch: str = "",
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
        start: bool = False,
        sandbox_shown: bool = False,
    ) -> Assignment:
        """Approve a draft, by a person's decision.

        ``expected_hash`` is the SHA-256 the person was shown with the
        requirement, ``expected_repo_revision`` the revision of the
        registration they were shown, and ``expected_agent_revisions`` the
        revision of each agent they were shown, by its name. All are
        compared under the write lock with the rows as they are then, and
        the text with its own hash: a row changed since the person read
        it, in any of these, approves nothing. ``base_commit`` is what the
        command line read from the checkout and showed.

        The approval, what it copies from the registration and the audit
        record are one transaction. Raises :class:`ForgeRefused` when a
        check fails: what the step wrote is undone, and a ``forge.refused``
        record with the reason is written in its place. Raises
        :class:`StorageError` for an assignment that does not exist.

        ``sandbox_shown``: the person was shown that the repository is
        marked as the sandbox (decision 5). The approval stores the mark
        only if that is so **and** the row still has it under the write
        lock: never more than was shown, and never more than is stored.
        (The mark does not change the registration's revision, so the
        revision can't stand in for it.)

        Without ``start`` approving queues nothing, and the assignment is
        ``approved`` (ADR-0022, decision 23): what a command does while
        Forge's runs are switched off. With ``start`` the same write queues
        one task for the planner, stores the planning stage and leaves the
        assignment in ``planning``: all of it or none.
        """
        refusal: ForgeRefused | None = None
        approved: Assignment | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                # Nothing to name in a record: the ID is what somebody typed.
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            try:
                with self._database.step(connection):
                    approved = self._approve(
                        connection,
                        scope,
                        assignment_id,
                        expected_hash=expected_hash,
                        expected_repo_revision=expected_repo_revision,
                        expected_agent_revisions=expected_agent_revisions,
                        base_commit=base_commit,
                        base_branch=base_branch,
                        actor=actor,
                        confirmation=confirmation,
                        digest_key=digest_key,
                        now=now,
                        start=start,
                        sandbox_shown=sandbox_shown,
                    )
            except ForgeRefused as exc:
                refusal = exc
            except StorageError as exc:
                refusal = ForgeRefused("failed", exc.message)
            if refusal is not None:
                # The step is undone. The refusal is recorded in a step of
                # its own, and this transaction commits with only that.
                _record_refusal(
                    self._database, connection, scope, assignment_id, refusal.reason, actor, now
                )
        if refusal is not None or approved is None:
            raise refusal or StorageError(f"assignment {assignment_id} was not approved")
        return approved

    def _approve(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        *,
        expected_hash: str,
        expected_repo_revision: str,
        expected_agent_revisions: Mapping[str, str],
        base_commit: str,
        base_branch: str,
        actor: str,
        confirmation: str,
        digest_key: bytes | None,
        now: datetime,
        start: bool = False,
        sandbox_shown: bool = False,
    ) -> Assignment:
        what = f"assignment {assignment_id}"
        try:
            assignment = _existing(connection, scope, assignment_id)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        _held_to_four_eyes(connection, scope, assignment, actor, "approves it")
        if assignment.status != "draft" or not may_move(assignment.status, "approved"):
            raise ForgeRefused(
                "not_draft",
                f"{what} is {assignment.status}, not a draft: an assignment is approved once",
            )
        text = assignment.requirement
        actual = requirement_hash(text)
        if actual != assignment.requirement_sha256:
            raise ForgeRefused(
                "requirement_changed",
                f"the stored requirement of {what} is not the text that was stored (its hash "
                "does not match): nothing was approved. Cancel it and create it again",
            )
        if why_not_requirement(text) is not None or requirement_text(text) != text:
            # What `create` refuses is refused here again: a row somebody
            # wrote by hand may hold characters no terminal drew.
            raise ForgeRefused(
                "requirement_invalid",
                f"the stored requirement of {what} is not one that may be approved (it holds "
                "characters a terminal does not draw, or is too long): nothing was approved",
            )
        if _HASH.fullmatch(expected_hash) is None or expected_hash != actual:
            raise ForgeRefused(
                "requirement_changed",
                f"{what} is not the requirement that was shown (another sha256): nothing was "
                "approved. Look at it again",
            )
        try:
            repo = _get_repo(connection, scope, assignment.repo)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        if repo is None or repo.status != "registered":
            raise ForgeRefused(
                "repo_removed",
                f"repository {assignment.repo} is not registered (any more): nothing was approved",
            )
        if repo.revision != expected_repo_revision:
            raise ForgeRefused(
                "registration_changed",
                f"the registration of repository {repo.name} is not the one that was shown: "
                "nothing was approved. Look at it again",
            )
        roles = assignment.config.roles
        problem = roles.problem()
        if problem is not None:
            raise ForgeRefused("roles_incomplete", f"{what}: {problem}. Nothing was approved")
        planner: AgentRecord | None = None
        for role, agent in roles.named():
            try:
                found = _get_agent(connection, scope, agent)
            except StorageError as exc:
                raise ForgeRefused("invalid", exc.message) from exc
            if role == "planner":
                planner = found
            if found is None or found.status != "enabled":
                raise ForgeRefused(
                    "agent_unavailable",
                    f"agent {agent} (the {role} of {what}) "
                    + ("does not exist" if found is None else "is disabled")
                    + ": nothing was approved",
                )
            if found.revision != expected_agent_revisions.get(agent):
                # Its tools, its model or its limits were changed after
                # the person read them (or it was never shown at all).
                raise ForgeRefused(
                    "agents_changed",
                    f"agent {agent} (the {role} of {what}) is not as it was shown: nothing "
                    "was approved. Look at it again",
                )
        try:
            approval = Approval(
                base_commit=base_commit,
                base_branch=base_branch,
                checkout=repo.path,
                repo_revision=repo.revision,
                writable=repo.config.writable,
                protected=repo.config.all_protected(),
                unreadable=repo.config.unreadable,
                sandbox=sandbox_shown and repo.config.sandbox,
            )
        except ValidationError as exc:
            raise ForgeRefused(
                "invalid", f"what was read from the checkout of {what} is not a commit"
            ) from exc
        key = (scope.user_id, scope.workspace_id)
        busy = f"another assignment holds the checkout of repository {repo.name}"
        for holder, held, ours in connection.execute(_SQL_HOLDERS, key).fetchall():
            # The same directory, or one inside the other: registrations
            # are kept apart within a workspace, and this looks again,
            # across all of them.
            if not paths_overlap(repo.path, _shown(held)):
                continue
            where = f" ({_shown(holder)})" if ours else ", in another workspace"
            raise ForgeRefused(
                "checkout_busy",
                f"{busy}, or of one inside or around it{where}: one assignment per checkout. "
                "Nothing was approved",
            )
        try:
            with self._database.step(connection):
                values = (
                    approval.model_dump_json(),
                    repo.path,
                    _stamp(now),
                    actor,
                    *key,
                    assignment_id,
                )
                # One of two statements, each a constant that names the
                # state it sets: no statement is handed a state.
                if start:
                    changed = connection.execute(_SQL_APPROVE_AND_PLAN, values).rowcount
                else:
                    changed = connection.execute(_SQL_APPROVE, values).rowcount
        except StorageError as exc:
            if "UNIQUE" not in exc.message:
                raise
            # SQLite's own refusal: an assignment of another workspace
            # holds this directory.
            raise ForgeRefused(
                "checkout_busy", f"{busy}, in another workspace. Nothing was approved"
            ) from exc
        if changed != 1:  # pragma: no cover - it was a draft under this write lock
            raise ForgeRefused("not_draft", f"{what} is not a draft")
        approved = _existing(connection, scope, assignment_id)
        task_id = ""
        if start:
            if planner is None:  # pragma: no cover - the roles were complete above
                raise ForgeRefused("roles_incomplete", f"{what} has no planner")
            # The planner's task, in this write. Its objective is the
            # harness's words around the requirement, between two lines
            # with a token chosen here, for this one task.
            task_id = _queue_stage(
                connection,
                scope,
                approved,
                "planning",
                planner,
                planning_objective(approved, secrets.token_hex(_OBJECTIVE_TOKEN_BYTES)),
                actor,
                now,
            )
        append_record(
            connection,
            scope,
            AuditEntry(
                type=FORGE_ASSIGNMENT_APPROVED,
                actor=actor,
                data={
                    **_provenance(approved),
                    "base_commit": approval.base_commit,
                    "writable": len(approval.writable),
                    "protected": len(approval.protected),
                    "unreadable": len(approval.unreadable),
                    "chars": len(text),
                    "confirmation": confirmation,
                    **({"task": task_id} if task_id else {}),
                    # Named only where it is so: this assignment's runs may
                    # use a hosted provider while the mark stays.
                    **({"sandbox": True} if approval.sandbox else {}),
                    **_requirement_digest(digest_key, text),
                },
            ),
            now,
        )
        return approved

    def record_refusal(
        self,
        scope: Scope,
        assignment_id: str,
        reason: RefusalReason,
        *,
        actor: str,
        what: str = "approve",
        task_id: str = "",
    ) -> None:
        """Record that an approval was refused before it reached
        :meth:`approve`, for a reason only the command line can see (the
        checkout moved between the question and the answer). Since slice 3
        also for a plan's approval (``what="plan"``) and for a run that was
        not started (``what="run"``, with its task). Changes no assignment."""
        if _ASSIGNMENT_ID.fullmatch(assignment_id) is None or what not in _REFUSED_WHAT:
            return
        with self._database.transaction(write=True) as connection:
            _record_refusal(
                self._database,
                connection,
                scope,
                assignment_id,
                reason,
                actor,
                self._clock(),
                what=what,
                task_id=task_id,
            )

    def refuse_run(
        self, scope: Scope, assignment_id: str, reason: RefusalReason, *, task_id: str
    ) -> bool:
        """Record that a claimed task of a stage was not run, and **fail
        the assignment in the same transaction** if it is still in the
        stage that task was queued for (review L1 and L2): a stage whose
        task was refused would be refused again, so it does not wait for
        the task's attempts to run out. True when the assignment failed
        here. Changes nothing else."""
        if _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
            return False
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            _record_refusal(
                self._database,
                connection,
                scope,
                assignment_id,
                reason,
                FORGE_ACTOR,
                now,
                what="run",
                task_id=task_id,
            )
            return _fail_refused(
                self._database, connection, scope, assignment_id, task_id, reason, now
            )

    def why_not_open(
        self, scope: Scope, assignment_id: str, *, task_id: str, lease_token: str
    ) -> tuple[ToolRefusal, str] | None:
        """Why a tool of the run that holds ``lease_token`` may not read
        now, or None (:class:`~vanthor.memory.forge.Changes`, review L3).
        From the stored rows, in one read: nothing a tool was built with
        is believed."""
        what = f"assignment {assignment_id}"
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < STAGES_VERSION:
                return "state", f"{what} has no stage: nothing of it is read"
            try:
                assignment = _get_assignment(connection, scope, assignment_id)
                if assignment is None or assignment.approval is None:
                    return "state", f"{what} is not approved (any more): nothing of it is read"
                if assignment.status not in TOOL_STAGES:
                    return (
                        "state",
                        f"{what} is {assignment.status}: nothing of it is read (any more)",
                    )
                repo = _get_repo(connection, scope, assignment.repo)
                if repo is None or repo.status != "registered":
                    return (
                        "state",
                        f"repository {assignment.repo} is not registered (any more): nothing "
                        "of it is read",
                    )
                if sandbox_withdrawn(repo, assignment.approval):
                    # Decision 98: the mark a person cleared stops a run
                    # that is going on, at its next call.
                    return "state", f"{what} {SANDBOX_CLEARED}"
                return _run_refusal(
                    connection,
                    scope,
                    assignment_id,
                    assignment.status,  # type: ignore[arg-type]  # a stage's name, checked above
                    task_id,
                    lease_token,
                )
            except StorageError:
                return "invalid", f"the stored {what} can't be read"

    # ================================================================ stages (slice 3)
    def get_stage(self, scope: Scope, assignment_id: str, stage: StageName) -> Stage | None:
        """One stage of an assignment, or None when no task was queued for
        it. Raises :class:`StorageError` for a row that can't be read. A
        database from before migration 17 has none."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < STAGES_VERSION:
                return None
            return _get_stage(connection, scope, assignment_id, stage)

    def stage_of_task(self, scope: Scope, task_id: str) -> tuple[str, StageName] | None:
        """The assignment and the stage a task was queued for, or None for
        a task that is no stage's: every task a person, a schedule, a
        trigger or a delegation queued. Raises :class:`StorageError` for a
        row that can't be read: such a task is not run as an ordinary one."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < STAGES_VERSION:
                return None
            row = connection.execute(
                _SQL_STAGE_OF_TASK, (scope.user_id, scope.workspace_id, task_id)
            ).fetchone()
        if row is None:
            return None
        assignment_id, stage = _shown(row[0]), _shown(row[1])
        if _ASSIGNMENT_ID.fullmatch(assignment_id) is None or stage not in STAGE_ROLE:
            raise StorageError(f"the stored stage of task {task_id} is not valid and can't be used")
        return assignment_id, stage  # type: ignore[return-value]  # checked above

    def stage_revision(self, scope: Scope, task_id: str) -> str | None:
        """The revision of its agent that the stage of ``task_id`` was
        queued for (ADR-0027), or None for a task that is no stage's (any
        more). ``""`` for a stage that was queued before migration 25:
        nothing stored says which agent a person approved for it, and a
        current agent record can't prove it afterwards, so the answer is
        "none", and such a stage is not run.

        Forge wrote the value in the write that queued the task, and a fix
        round replaces task and value together: for one task it never
        changes. So a run compares it once, with the agent its claim was
        granted for, and needs no lock for that."""
        with self._database.transaction(write=False) as connection:
            version = readable_version(self._database, connection)
            if version < STAGES_VERSION:
                return None
            if version < STAGE_REVISION_VERSION:
                row = connection.execute(
                    _SQL_STAGE_OF_TASK, (scope.user_id, scope.workspace_id, task_id)
                ).fetchone()
                return None if row is None else ""
            row = connection.execute(
                _SQL_STAGE_REVISION, (scope.user_id, scope.workspace_id, task_id)
            ).fetchone()
        return None if row is None else _shown(row[0])

    def open_stages(self, scope: Scope) -> tuple[str, ...]:
        """The assignments of ``scope`` whose stage's task is still open
        (``planning`` or ``working``), oldest first: what :meth:`settle_stage` is
        asked about. IDs only, so that one row that can't be read hides no
        other."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < STAGES_VERSION:
                return ()
            rows = connection.execute(
                _SQL_OPEN_ASSIGNMENTS, (scope.user_id, scope.workspace_id, MAX_LIST_LIMIT)
            ).fetchall()
        return tuple(_shown(row[0]) for row in rows)

    def settle_stage(
        self, scope: Scope, assignment_id: str, *, digest_key: bytes | None = None
    ) -> AssignmentStatus | None:
        """Move an assignment out of ``planning``, ``working`` or
        ``reviewing`` if its
        stage's task is over, with the audit record, in one transaction.
        Returns the state it is in now, or None when nothing changed (the
        task is still queued or running, or the assignment is in no stage).

        Everything is read here, under the write lock, from the stored
        rows: the state, the stage, the task's status and its stored
        answer. Nothing a caller says decides, and nothing a model wrote
        names a state. A completed planner's task: its answer becomes the
        plan, unchanged, and the assignment is ``plan_ready``. An answer
        that can't be a plan (empty, too long, with characters a terminal
        does not draw) is not repaired: the stage fails. A completed
        coder's task: the reviewer's task is queued in this same write and
        the assignment is ``reviewing``, or, where no reviewer can be
        queued, ``ready`` with the reason stored (slice 4). A task that
        failed, was cancelled or is gone: ``failed``. A reviewer's task
        that is over, however it ended: ``ready``, with the verdict the
        harness read or with none (:meth:`_settle_review`). An assignment
        whose runs have reached its cost limit: ``failed`` with
        ``cost_limit``. Calling it again changes nothing.
        """
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                return None
            status, repo = _shown(state[0]), _shown(state[1])
            if status not in STAGE_ROLE:
                return None
            named: dict[str, object] = {
                "assignment": assignment_id,
                "repo": repo if _NAME.fullmatch(repo) else "(not a name)",
                "stage": status,
            }
            if status == "reviewing":
                return self._settle_review(connection, scope, assignment_id, named, now)
            failure: StageFailure | None = None
            stage: Stage | None = None
            plan: str | None = None
            try:
                stage = _get_stage(connection, scope, assignment_id, status)  # type: ignore[arg-type]
                task = None if stage is None else _get_task(connection, scope, stage.task_id)
            except StorageError:
                task, failure = None, "invalid"
            if stage is not None:
                named["task"] = stage.task_id
            if failure is None:
                if stage is None or task is None:
                    failure = "task_gone"
                elif task.status == "failed":
                    failure = (
                        "cost_limit"
                        if _spent_out(connection, scope, assignment_id, task)
                        else "task_failed"
                    )
                elif task.status == "cancelled":
                    failure = "task_cancelled"
                elif task.status != "completed":
                    # Queued (also: queued again after a failed attempt)
                    # or running. The stage is still open.
                    return None
                elif status == "planning":
                    # The answer, read as bytes and decoded strictly.
                    answer = connection.execute(
                        _SQL_TASK_ANSWER, (scope.user_id, scope.workspace_id, stage.task_id)
                    ).fetchone()
                    try:
                        (plan,) = _cells(tuple(answer or (None,)))
                    except ValueError:
                        plan, failure = None, "plan_not_shown"
                    if failure is None:
                        failure = why_not_plan(plan)
                elif (
                    readable_version(self._database, connection) >= _INTENT_VERSION
                    and connection.execute(_SQL_INTENT, key).fetchone()
                ):
                    failure = "invalid"
                elif (
                    readable_version(self._database, connection) >= CHANGES_VERSION
                    and connection.execute(_SQL_CHANGE_SIZES, key).fetchone() is None
                ):
                    # The coder answered and wrote nothing (every call may
                    # have been denied): not something to call ready.
                    failure = "no_changes"
                elif _fix_wrote_nothing(connection, scope, assignment_id, stage.task_id):
                    # The same for a fix round (slice 6): its coder wrote
                    # no file, so there is nothing new to review or push.
                    failure = "no_changes"
            if failure is None and _limit_reached(connection, scope, assignment_id):
                # The stage did what it was for, and its runs took the
                # last of what the assignment may cost (the one model call
                # that crosses a limit is paid for when it is known). No
                # stage follows: not the coder's, and not the reviewer's.
                failure = "cost_limit"
            if failure is None and status == "planning" and plan is not None:
                # Written once, as the task stored it: it was cleaned of
                # secrets there, and no character is changed after that.
                stored = connection.execute(_SQL_STORE_PLAN, (plan, plan_hash(plan), *key)).rowcount
                if stored != 1:
                    failure = "invalid"
            if failure is not None:
                connection.execute(_SQL_STAGE_FAILED, key)
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=FORGE_STAGE_FAILED,
                        actor=FORGE_ACTOR,
                        data={**named, "reason": failure},
                    ),
                    now,
                )
                return "failed"
            if status == "planning" and plan is not None:
                connection.execute(_SQL_PLAN_READY, key)
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=FORGE_PLAN_READY,
                        actor=FORGE_ACTOR,
                        data={
                            **named,
                            "chars": len(plan),
                            **(
                                {}
                                if digest_key is None
                                else {"plan_hmac_sha256": plan_hmac(digest_key, plan)}
                            ),
                        },
                    ),
                    now,
                )
                return "plan_ready"
            if stage is None or task is None:  # pragma: no cover - a failure above
                return None
            return self._complete_working(connection, scope, assignment_id, named, task, now)

    # ================================================================ the review (slice 4)
    def _complete_working(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        named: dict[str, object],
        work: TaskRecord,
        now: datetime,
    ) -> AssignmentStatus:
        """End the working stage whose task completed with a change set,
        and queue the reviewer's task **in this same write** (section 18):
        there is no moment at which the work is over and its review does
        not exist yet.

        Who reviews is read here, from stored rows: the agent the
        assignment names, and never the agent that planned or wrote the
        change. The task is a row like every other (``insert_task``, with
        ``task.enqueued``), in the chain of the coder's task, with the
        harness's own objective and a token chosen now, after the change
        was written.

        **A review that can't be queued does not hold the change set
        back** (ADR-0021, decision 36): the assignment is ``ready``, its
        review says ``none`` with one word for why, and
        ``forge.review.skipped`` says the same. The step that queues is a
        savepoint: if it fails, the working stage still ends."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        completed = AuditEntry(type=FORGE_STAGE_COMPLETED, actor=FORGE_ACTOR, data=named)
        about = {"assignment": assignment_id, "repo": named["repo"]}
        stamp = _stamp(now)
        why: ReviewSkip = "failed"
        name = ""
        # A fix round's work (slice 6): its review is written into the
        # rows the first round's review left, which then say nothing of
        # the earlier verdict.
        try:
            again = any(one.task_id == work.id for one in _rounds(connection, scope, assignment_id))
        except StorageError:
            again = False
        try:
            with self._database.step(connection):
                why, name, reviewer = _who_reviews(connection, scope, assignment_id, work)
                if reviewer is not None:
                    if connection.execute(_SQL_START_REVIEW, key).rowcount != 1:  # pragma: no cover
                        raise StorageError(f"assignment {assignment_id} is not working any more")
                    task_id = _queue_stage(
                        connection,
                        scope,
                        assignment_id,
                        "reviewing",
                        reviewer,
                        REVIEW_OBJECTIVE,
                        FORGE_ACTOR,
                        now,
                        # In the chain of the task it reviews, like every
                        # task the harness queues for another (ADR-0021,
                        # decision 18): one count, not a new one.
                        reviews=work,
                        again=again
                        and _get_stage(connection, scope, assignment_id, "reviewing") is not None,
                    )
                    _write_review(
                        connection,
                        key,
                        (reviewer.id, task_id, work.id, new_verdict_token(), "", "", stamp, None),
                        again=again,
                    )
                    append_record(connection, scope, completed, now)
                    append_record(
                        connection,
                        scope,
                        AuditEntry(
                            type=FORGE_REVIEW_QUEUED,
                            actor=FORGE_ACTOR,
                            data={
                                **about,
                                "task": task_id,
                                "reviewer": reviewer.id,
                                "work_task": work.id,
                            },
                        ),
                        now,
                    )
                    return "reviewing"
        except StorageError:
            why = "failed"
        skipped = AuditEntry(
            type=FORGE_REVIEW_SKIPPED,
            actor=FORGE_ACTOR,
            data={
                **about,
                "reason": why,
                "work_task": work.id,
                **({"reviewer": name} if _NAME.fullmatch(name) else {}),
            },
        )
        try:
            with self._database.step(connection):
                connection.execute(_SQL_WORK_READY, key)
                _write_review(
                    connection,
                    key,
                    (
                        name if _NAME.fullmatch(name) else "",
                        "",
                        work.id,
                        "",
                        "none",
                        why,
                        stamp,
                        stamp,
                    ),
                    again=again,
                )
                append_record(connection, scope, completed, now)
                append_record(connection, scope, skipped, now)
                return "ready"
        except StorageError:
            pass
        # Not even the row that says "no review" could be written. The
        # change set is ready all the same, and a change set without a
        # review's row is shown as one with no verdict.
        connection.execute(_SQL_WORK_READY, key)
        append_record(connection, scope, completed, now)
        return "ready"

    def _settle_review(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        named: dict[str, object],
        now: datetime,
    ) -> AssignmentStatus | None:
        """End the review of an assignment in ``reviewing`` if its task is
        over, inside the caller's write. None while the task is queued or
        running for a reviewer that can run it.

        **The verdict is read here, once, from the stored answer of the
        reviewer's task**, by the parser every check is read by: the last
        line must carry this review's token and one of three words, and
        anything else is ``unsure``, marked as not readable, never
        ``accepted``. It is stored with whether the run that answered was
        shown the whole diff.

        **Everything else ends in ``ready`` without a verdict** (decision
        36: a check that could not be made holds nothing back): a task
        that failed, was cancelled or is gone, a run that was refused, and
        a reviewer that was switched off or removed while its task was
        queued, whose task is cancelled here, in this write. The one
        exception is the cost limit: an assignment that reached it has
        failed, in whatever stage."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        why: ReviewSkip | None = None
        detail = task_id = ""
        task: TaskRecord | None = None
        token = ""
        review: Review | None = None
        try:
            stage = _get_stage(connection, scope, assignment_id, "reviewing")
            task = None if stage is None else _get_task(connection, scope, stage.task_id)
            task_id = "" if stage is None else stage.task_id
            review = _get_review(connection, scope, assignment_id)
            row = connection.execute(_SQL_REVIEW_MARK, key).fetchone()
            if row is not None and _shown(row[1]) == task_id:
                token = _shown(row[0])
        except StorageError:
            why = "invalid"
        if why is None:
            if task is None or review is None:
                why = "task_gone"
            elif task.status == "queued":
                try:
                    reviewer = _get_agent(connection, scope, task.agent_id)
                except StorageError:
                    reviewer = None
                if reviewer is not None and reviewer.status == "enabled":
                    return None
                # Nobody is left to run it (ADR-0021, decision 43): a
                # queued task of an agent that is off is never due, and
                # the assignment would wait for it for ever.
                cancel_queued_task(
                    connection,
                    scope,
                    task.id,
                    agent_id=task.agent_id,
                    actor=FORGE_ACTOR,
                    because="reviewer_withdrawn",
                    now=now,
                )
                why = "reviewer_withdrawn"
            elif task.status == "running":
                return None
            elif task.status == "cancelled":
                why = "task_cancelled"
            elif task.status == "failed":
                code = task.error_code
                if code.startswith(_REFUSED_PREFIX) and _WORD.fullmatch(
                    code[len(_REFUSED_PREFIX) :]
                ):
                    why, detail = "run_refused", code[len(_REFUSED_PREFIX) :]
                else:
                    why = "task_failed"
                if _spent_out(connection, scope, assignment_id, task):
                    return self._review_none(
                        connection, scope, assignment_id, named, why, "cost_limit", task_id, now,
                        cost=True,
                    )  # fmt: skip
        if why is not None:
            return self._review_none(
                connection, scope, assignment_id, named, why, detail, task_id, now
            )
        if task is None or review is None:  # pragma: no cover - handled above
            return None
        # Completed. The answer, read as bytes and decoded strictly: bytes
        # that are not text are no verdict.
        answer = connection.execute(
            _SQL_TASK_ANSWER, (scope.user_id, scope.workspace_id, task.id)
        ).fetchone()
        try:
            (text,) = _cells(tuple(answer or (None,)))
        except ValueError:
            text = None
        verdict, parsed, reason = parse_verdict(text, token)
        fully = (
            review.shown_run == task.runs
            and 0 < review.total_files == review.shown_files
            and bool(review.shown_sha256)
        )
        try:
            with self._database.step(connection):
                written = connection.execute(
                    _SQL_REVIEW_VERDICT,
                    (verdict, 1 if parsed else 0, 1 if fully else 0, reason, _stamp(now), *key),
                ).rowcount
                if written != 1:
                    raise StorageError(f"the review of assignment {assignment_id} has ended")
                connection.execute(_SQL_REVIEW_READY, key)
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=FORGE_REVIEW_VERDICT,
                        actor=FORGE_ACTOR,
                        execution_id=task.execution_id or NO_EXECUTION,
                        data={
                            "assignment": assignment_id,
                            "repo": named["repo"],
                            "task": task.id,
                            "reviewer": task.agent_id,
                            "run": task.runs,
                            "verdict": verdict,
                            "parsed": parsed,
                            "fully_shown": fully,
                        },
                    ),
                    now,
                )
        except StorageError:
            return self._review_none(
                connection, scope, assignment_id, named, "failed", "", task_id, now
            )
        return "ready"

    def _review_none(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        named: dict[str, object],
        why: ReviewSkip,
        detail: str,
        task_id: str,
        now: datetime,
        *,
        cost: bool = False,
    ) -> AssignmentStatus:
        """End a review without a verdict: the review's row says ``none``
        and why, and the assignment is ``ready``, with
        ``forge.review.skipped``. With ``cost`` the assignment fails
        instead, with ``cost_limit``: its limit holds in every stage.
        If the row can't be written the move is made all the same: a
        review never holds an assignment in ``reviewing``."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        detail = detail if _WORD.fullmatch(detail) else ""
        try:
            with self._database.step(connection):
                connection.execute(_SQL_REVIEW_NONE, (why, detail, _stamp(now), *key))
        except StorageError:
            pass
        if cost:
            connection.execute(_SQL_STAGE_FAILED, key)
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_STAGE_FAILED,
                    actor=FORGE_ACTOR,
                    data={
                        **named,
                        "reason": "cost_limit",
                        **({"task": task_id} if _TASK_ID.fullmatch(task_id) else {}),
                    },
                ),
                now,
            )
            return "failed"
        connection.execute(_SQL_REVIEW_READY, key)
        append_record(
            connection,
            scope,
            AuditEntry(
                type=FORGE_REVIEW_SKIPPED,
                actor=FORGE_ACTOR,
                data={
                    "assignment": assignment_id,
                    "repo": named["repo"],
                    "reason": why,
                    **({"refused": detail} if detail else {}),
                    **({"task": task_id} if _TASK_ID.fullmatch(task_id) else {}),
                },
            ),
            now,
        )
        return "ready"

    def end_unopened_review(self, scope: Scope, task_id: str) -> str | None:
        """End the review whose queued task is ``task_id`` without a
        verdict, because the worker could not set up a run for its agent
        at all (18.12, M3). Returns the assignment's ID, or None when
        ``task_id`` is not the queued task of a review that is open: then
        nothing is changed.

        Why this exists: a worker that can't build the reviewer's provider
        (a key that is missing, a model that is not configured) claims
        nothing, so the task stays queued, and ``settle_stage`` waits for
        a queued task of an enabled agent. Without this the assignment
        would stay ``reviewing`` for ever. A review that can't be made
        holds nothing back (decision 75): the task is cancelled, the
        review says ``none`` (``reviewer_unopened``) and the assignment is
        ``ready``, in one write.

        What the worker hands in is the ID of a task it found due and
        could not start. Everything else is read here, under the write
        lock, from stored rows: that the task is a ``reviewing`` stage's,
        that its assignment is ``reviewing``, and that the task is still
        queued. A planner's or a coder's task is left alone: their stages
        can't be skipped, and they wait for a person to mend the agent."""
        with self._database.transaction(write=True) as connection:
            if readable_version(self._database, connection) < REVIEWS_VERSION:
                return None
            now = self._clock()
            row = connection.execute(
                _SQL_STAGE_OF_TASK, (scope.user_id, scope.workspace_id, task_id)
            ).fetchone()
            if row is None or _shown(row[1]) != "reviewing":
                return None
            assignment_id = _shown(row[0])
            if _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                return None
            key = (scope.user_id, scope.workspace_id, assignment_id)
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            if state is None or _shown(state[0]) != "reviewing":
                return None
            try:
                task = _get_task(connection, scope, task_id)
            except StorageError:
                return None
            if task is None or task.status != "queued":
                return None
            cancel_queued_task(
                connection,
                scope,
                task.id,
                agent_id=task.agent_id,
                actor=FORGE_ACTOR,
                because="reviewer_unopened",
                now=now,
            )
            repo = _shown(state[1])
            named: dict[str, object] = {"repo": repo if _NAME.fullmatch(repo) else "(not a name)"}
            self._review_none(
                connection, scope, assignment_id, named, "reviewer_unopened", "", task.id, now
            )
            return assignment_id

    def get_review(self, scope: Scope, assignment_id: str) -> Review | None:
        """The review of an assignment's change set, or None when its
        working stage has not completed (or completed before reviews
        existed). Raises :class:`StorageError` for a row that can't be
        read. Never the review's token."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < REVIEWS_VERSION:
                return None
            return _get_review(connection, scope, assignment_id)

    def record_shown(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        task_id: str,
        lease_token: str,
        shown_files: int,
        total_files: int,
        shown_chars: int,
        sha256: str,
    ) -> str:
        """Record what a reviewing run is about to be shown, and hand out
        the token its verdict line must carry. Called by the worker's
        helper for a task it claimed, before the run.

        Under the write lock, from stored rows: the assignment is in
        ``reviewing``, ``task_id`` is the task that stage was queued with,
        and the caller holds that task's lease (the queue's fencing token,
        as for a write). So the token reaches only the run that is the
        review, and what is stored as shown is what that run of the task
        was shown: a verdict counts as about the whole diff only if the
        run that gave it was shown the whole diff.

        Raises :class:`ForgeRefused` (``stage_closed``, ``invalid``)
        otherwise, and writes nothing."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        what = f"assignment {assignment_id}"
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            try:
                stage = (
                    _get_stage(connection, scope, assignment_id, "reviewing")
                    if state is not None and _shown(state[0]) == "reviewing"
                    else None
                )
                task = None if stage is None else _get_task(connection, scope, task_id)
            except StorageError as exc:
                raise ForgeRefused("invalid", exc.message) from exc
            if (
                stage is None
                or task is None
                or stage.task_id != task_id
                or _held(connection, scope, task_id, lease_token) is None
            ):
                raise ForgeRefused(
                    "stage_closed",
                    f"{what} is not being reviewed, or this is not the running task of its "
                    "review: nothing of it is shown",
                )
            row = connection.execute(_SQL_REVIEW_MARK, key).fetchone()
            token = "" if row is None or _shown(row[1]) != task_id else _shown(row[0])
            shown = (task.runs, shown_files, total_files, shown_chars, sha256)
            if (
                re.fullmatch(r"[0-9a-f]{16}", token) is None
                or _HASH.fullmatch(sha256) is None
                or min(shown_files, total_files, shown_chars) < 0
                or connection.execute(_SQL_REVIEW_SHOWN, (*shown, *key)).rowcount != 1
            ):
                raise ForgeRefused(
                    "invalid", f"the stored review of {what} can't be used: nothing is shown"
                )
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REVIEW_SHOWN,
                    actor=FORGE_ACTOR,
                    data={
                        "assignment": assignment_id,
                        "task": task_id,
                        "run": task.runs,
                        "files_shown": shown_files,
                        "files": total_files,
                        "chars": shown_chars,
                        "fully_shown": 0 < total_files == shown_files,
                    },
                ),
                now,
            )
            return token

    def cost_limit_reached(self, scope: Scope, assignment_id: str) -> bool:
        """Whether what the settled runs of an assignment were charged
        is its cost limit or more. A reservation that was not settled
        reaches nothing (18.12, M1). A look: what decides is the
        reservation, under the ledger's lock (``memory/sqlite_usage.py``).
        False for an assignment without a limit, and for a database from
        before the ledger named assignments."""
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < REVIEWS_VERSION:
                return False
            return _limit_reached(connection, scope, assignment_id)

    def approve_plan(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        expected_hash: str,
        expected_coder_revision: str,
        base_commit: str,
        actor: str,
        confirmation: str,
        digest_key: bytes | None = None,
    ) -> Assignment:
        """Approve the stored plan of an assignment, by a person's decision
        (gate 2, ADR-0022 decision 9), and queue the coder's task.

        ``expected_hash`` is the SHA-256 the person was shown with the
        plan, ``expected_coder_revision`` the revision of the coder whose
        tools were printed beside it (review L5: as gate 1 binds every
        agent it showed), and ``base_commit`` what the command line read
        from the checkout after the answer. Under the write lock: the assignment
        must be ``plan_ready``, the stored plan must have its stored hash
        and the hash that was shown and still be a text that may be shown,
        the registration must be the one the requirement was approved
        with, the coder must exist, be enabled and be as it was shown, and
        the checkout must be at the approved commit. Then the coder's task, the working
        stage, the state ``working`` and the audit record are one step.

        Raises :class:`ForgeRefused` when a check fails: the step is
        undone and a ``forge.refused`` record says why. Raises
        :class:`StorageError` for an assignment that does not exist.
        """
        refusal: ForgeRefused | None = None
        approved: Assignment | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            try:
                with self._database.step(connection):
                    approved = self._approve_plan(
                        connection,
                        scope,
                        assignment_id,
                        expected_hash=expected_hash,
                        expected_coder_revision=expected_coder_revision,
                        base_commit=base_commit,
                        actor=actor,
                        confirmation=confirmation,
                        digest_key=digest_key,
                        now=now,
                    )
            except ForgeRefused as exc:
                refusal = exc
            except StorageError as exc:
                refusal = ForgeRefused("failed", exc.message)
            if refusal is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    refusal.reason,
                    actor,
                    now,
                    what="plan",
                )
        if refusal is not None or approved is None:
            raise refusal or StorageError(f"the plan of {assignment_id} was not approved")
        return approved

    def _approve_plan(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        *,
        expected_hash: str,
        expected_coder_revision: str,
        base_commit: str,
        actor: str,
        confirmation: str,
        digest_key: bytes | None,
        now: datetime,
    ) -> Assignment:
        what = f"assignment {assignment_id}"
        nothing = "nothing was approved and nothing is written"
        try:
            assignment = _existing(connection, scope, assignment_id)
            stage = _get_stage(connection, scope, assignment_id, "planning")
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        _held_to_four_eyes(connection, scope, assignment, actor, "approves its plan")
        approval = assignment.approval
        if (
            assignment.status != "plan_ready"
            or not may_move(assignment.status, "working")
            or approval is None
            or stage is None
            or stage.plan is None
        ):
            raise ForgeRefused(
                "not_plan_ready",
                f"{what} is {assignment.status}: it has no plan that waits for a person",
            )
        plan = stage.plan
        actual = plan_hash(plan)
        if actual != stage.plan_sha256:
            raise ForgeRefused(
                "plan_changed",
                f"the stored plan of {what} is not the text that was stored (its hash does "
                f"not match): {nothing}. Cancel the assignment",
            )
        if why_not_plan(plan) is not None:
            raise ForgeRefused(
                "plan_invalid",
                f"the stored plan of {what} is not one that may be approved (it holds "
                f"characters a terminal does not draw, or is too long): {nothing}",
            )
        if _HASH.fullmatch(expected_hash) is None or expected_hash != actual:
            raise ForgeRefused(
                "plan_changed",
                f"the plan of {what} is not the one that was shown (another sha256): "
                f"{nothing}. Look at it again",
            )
        try:
            repo = _get_repo(connection, scope, assignment.repo)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        if repo is None or repo.status != "registered":
            raise ForgeRefused(
                "repo_removed",
                f"repository {assignment.repo} is not registered (any more): {nothing}",
            )
        if repo.revision != approval.repo_revision or repo.path != approval.checkout:
            # Removed and registered again since the requirement was
            # approved: other paths may be writable now, and the approval
            # copied the old ones. A person starts again from a draft.
            raise ForgeRefused(
                "registration_changed",
                f"the registration of repository {repo.name} is not the one {what} was "
                f"approved with: {nothing}. Cancel the assignment and create it again",
            )
        coder_name = assignment.config.roles.coder
        try:
            coder = _get_agent(connection, scope, coder_name)
        except StorageError as exc:
            raise ForgeRefused("invalid", exc.message) from exc
        if coder is None or coder.status != "enabled":
            raise ForgeRefused(
                "agent_unavailable",
                f"agent {coder_name} (the coder of {what}) "
                + ("does not exist" if coder is None else "is disabled")
                + f": {nothing}",
            )
        if coder.revision != expected_coder_revision:
            # Changed since its tools and limits were printed beside the
            # plan: the yes was for the agent as it was shown.
            raise ForgeRefused(
                "agents_changed",
                f"agent {coder_name} (the coder of {what}) was changed since it was shown: "
                f"{nothing}. Look at the plan again",
            )
        if base_commit != approval.base_commit:
            raise ForgeRefused(
                "checkout_moved",
                f"the checkout of repository {repo.name} is not at commit "
                f"{approval.base_commit[:12]}, which {what} was approved at: {nothing}",
            )
        if _limit_reached(connection, scope, assignment_id):
            # No stage is queued for an assignment that has nothing left
            # (section 9). The planner's run alone can take all of it.
            raise ForgeRefused(
                "cost_limit",
                f"the cost limit of {what} is reached by what its runs have cost so far: "
                f"{nothing}. Cancel it and create it again with a higher limit",
            )
        key = (scope.user_id, scope.workspace_id, assignment_id)
        if connection.execute(_SQL_START_WORKING, key).rowcount != 1:  # pragma: no cover
            raise ForgeRefused("not_plan_ready", f"{what} has no plan that waits for a person")
        working = _existing(connection, scope, assignment_id)
        task_id = _queue_stage(
            connection,
            scope,
            working,
            "working",
            coder,
            working_objective(working, plan, secrets.token_hex(_OBJECTIVE_TOKEN_BYTES)),
            actor,
            now,
        )
        append_record(
            connection,
            scope,
            AuditEntry(
                type=FORGE_PLAN_APPROVED,
                actor=actor,
                data={
                    **_provenance(working),
                    "base_commit": approval.base_commit,
                    "task": task_id,
                    "chars": len(plan),
                    "confirmation": confirmation,
                    **(
                        {}
                        if digest_key is None
                        else {"plan_hmac_sha256": plan_hmac(digest_key, plan)}
                    ),
                },
            ),
            now,
        )
        return working

    def check_base(self, scope: Scope, assignment_id: str, *, task_id: str, commit: str) -> bool:
        """Record that the checkout was read again and is at the approved
        commit, before a run of a stage starts (ADR-0022, section 16.11,
        "a rule slice 3 must build", and since the review of slice 3 for
        the planning stage too). ``commit`` is what the caller just read
        from the checkout's ``.git``, and ``task_id`` the task it holds.

        Under the write lock: the assignment must be in a stage, the task
        must be the one that stage was queued with and must be running,
        and ``commit`` must be the approval's base commit. Then the
        stage's row names **this run of the task** (the queue's own count
        of its runs) as the one the checkout was read for: until it does,
        :meth:`record_write` writes nothing and :meth:`why_not_open` opens
        nothing for that run. True when this was the stage's first look
        (with ``forge.base.checked``), False for a later run's.

        Raises :class:`ForgeRefused` otherwise, with ``checkout_moved`` for
        another commit, and leaves a ``forge.refused`` record that names
        the task. **A refused look fails the assignment in the same
        transaction**: what a run of it already wrote stays as it is, and
        no run of it writes again. Raises :class:`StorageError` for no such
        assignment.
        """
        refusal: ForgeRefused | None = None
        first = False
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            what = f"assignment {assignment_id}"
            try:
                with self._database.step(connection):
                    try:
                        assignment = _existing(connection, scope, assignment_id)
                        name = assignment.status
                        stage = (
                            _get_stage(connection, scope, assignment_id, name)  # type: ignore[arg-type]
                            if name in TOOL_STAGES
                            else None
                        )
                        task = None if stage is None else _get_task(connection, scope, task_id)
                    except StorageError as exc:
                        raise ForgeRefused("invalid", exc.message) from exc
                    approval = assignment.approval
                    if (
                        approval is None
                        or stage is None
                        or stage.task_id != task_id
                        or task is None
                        or task.status != "running"
                    ):
                        raise ForgeRefused(
                            "stage_closed",
                            f"{what} is {assignment.status}, or this is not the running task "
                            "of its stage: nothing of it is read or written",
                        )
                    if commit != approval.base_commit:
                        raise ForgeRefused(
                            "checkout_moved",
                            f"the checkout of {what} is not at commit "
                            f"{approval.base_commit[:12]}, which it was approved at: nothing "
                            "of it is read or written, and the assignment has failed",
                        )
                    marked = (*key, stage.stage)
                    first = (
                        connection.execute(_SQL_BASE_CHECKED, (_stamp(now), *marked)).rowcount == 1
                    )
                    connection.execute(_SQL_RUN_CHECKED, (task.runs, *marked, task.runs))
                    if first:
                        append_record(
                            connection,
                            scope,
                            AuditEntry(
                                type=FORGE_BASE_CHECKED,
                                actor=FORGE_ACTOR,
                                data={
                                    "assignment": assignment_id,
                                    "repo": assignment.repo,
                                    "stage": stage.stage,
                                    "base_commit": approval.base_commit,
                                    **({"task": task_id} if _TASK_ID.fullmatch(task_id) else {}),
                                },
                            ),
                            now,
                        )
            except ForgeRefused as exc:
                refusal = exc
            except StorageError as exc:
                refusal = ForgeRefused("failed", exc.message)
            if refusal is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    refusal.reason,
                    FORGE_ACTOR,
                    now,
                    what="run",
                    task_id=task_id,
                )
                _fail_refused(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    task_id,
                    refusal.reason,
                    now,
                )
        if refusal is not None:
            raise refusal
        return first

    # ================================================================ the coder's process
    def coder_process_runs_today(self, scope: Scope) -> int:
        """How many runs of the Claude Code CLI this user has started on
        the current UTC day, in every workspace (ADR-0026, section 10).
        Only looks."""
        with self._database.transaction(write=False) as connection:
            if connection.execute(_SQL_TABLE_EXISTS, ("audit_log",)).fetchone() is None:
                return 0
            return _coder_runs(connection, scope, self._clock())

    def start_coder_process(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        task_id: str,
        lease_token: str,
        model: str,
        files: int,
        total_bytes: int,
    ) -> int:
        """Count one run of the Claude Code CLI as the coder of the working
        stage, and record that it starts (ADR-0026, sections 10 and 11).

        Under the write lock, and before any process exists: the run that
        holds ``lease_token`` for ``task_id`` must be the one the checkout
        was read again for (:meth:`check_base`), and the user must have
        started fewer than ``MAX_CODER_PROCESS_RUNS_PER_DAY`` such runs on
        this UTC day, counted over all of the user's workspaces. The count
        is of the
        ``forge.coder_process.started`` records, which nothing removes:
        the record this writes is what the next call counts. Returns which
        run of the day this is.

        Raises :class:`ForgeRefused` otherwise (``coder_process_limit``, or
        ``stage_closed``), with a ``forge.refused`` record, and **fails the
        assignment in the same transaction**, as a refused look at the
        checkout does. Raises :class:`StorageError` for no such assignment.
        """
        refusal: ForgeRefused | None = None
        number = 0
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            what = f"assignment {assignment_id}"
            try:
                with self._database.step(connection):
                    try:
                        assignment = _existing(connection, scope, assignment_id)
                        stale = (
                            ("state", f"{what} is {assignment.status}, not working")
                            if assignment.status not in WRITABLE_STATES
                            else _run_refusal(
                                connection, scope, assignment_id, "working", task_id, lease_token
                            )
                        )
                        task = _get_task(connection, scope, task_id)
                    except StorageError as exc:
                        raise ForgeRefused("invalid", exc.message) from exc
                    if stale is not None or task is None:
                        raise ForgeRefused(
                            "stage_closed",
                            f"{what}: {stale[1] if stale else 'its task is gone'}. The Claude "
                            "Code coder was not started",
                        )
                    started = _coder_runs(connection, scope, now)
                    if started >= MAX_CODER_PROCESS_RUNS_PER_DAY:
                        raise ForgeRefused(
                            "coder_process_limit",
                            f"user {scope.user_id} has started {started} run(s) of the Claude "
                            "Code coder today (UTC, in all workspaces), and "
                            f"{MAX_CODER_PROCESS_RUNS_PER_DAY} is the most a day has (ADR-0026, "
                            f"decision 8): the coder of {what} was not started, and the "
                            "assignment has failed. Create it again tomorrow",
                        )
                    number = started + 1
                    append_record(
                        connection,
                        scope,
                        AuditEntry(
                            type=FORGE_CODER_STARTED,
                            actor=FORGE_ACTOR,
                            data={
                                "assignment": assignment_id,
                                "repo": assignment.repo,
                                "task": task_id,
                                "run": task.runs,
                                "model": model if _MODEL_NAME.fullmatch(model) else "(not a name)",
                                "files": max(0, int(files)),
                                "bytes": max(0, int(total_bytes)),
                                "run_of_day": number,
                                "runs_per_day": MAX_CODER_PROCESS_RUNS_PER_DAY,
                            },
                        ),
                        now,
                    )
            except ForgeRefused as exc:
                refusal = exc
            except StorageError as exc:
                refusal = ForgeRefused("failed", exc.message)
            if refusal is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    refusal.reason,
                    FORGE_ACTOR,
                    now,
                    what="run",
                    task_id=task_id,
                )
                _fail_refused(
                    self._database, connection, scope, assignment_id, task_id, refusal.reason, now
                )
        if refusal is not None:
            raise refusal
        return number

    def end_coder_process(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        task_id: str,
        ended: str,
        version: str = "",
        turns: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        changed: int = 0,
        written: int = 0,
        refused: int = 0,
        deleted: int = 0,
        outside: int = 0,
    ) -> None:
        """Record how a run of the Claude Code CLI ended
        (``forge.coder_process.ended``): one word, the CLI's version as it
        said it, and counts (``outside``: how many names changed where the
        CLI must not write, which ends the run as ``outside_write``).
        Changes no row. Never a path and never
        anything the process printed: ``ended`` and ``version`` are stored
        only in the shape of a word and of a version."""
        if _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
            return
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            if connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone() is None:
                return
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_CODER_ENDED,
                    actor=FORGE_ACTOR,
                    data={
                        "assignment": assignment_id,
                        **({"task": task_id} if _TASK_ID.fullmatch(task_id) else {}),
                        "ended": ended if _WORD.fullmatch(ended) else "invalid",
                        "version": version if _CLI_VERSION.fullmatch(version) else "",
                        "turns": max(0, int(turns)),
                        "input_tokens": max(0, int(input_tokens)),
                        "output_tokens": max(0, int(output_tokens)),
                        "changed": max(0, int(changed)),
                        "written": max(0, int(written)),
                        "refused": max(0, int(refused)),
                        "deleted": max(0, int(deleted)),
                        "outside": max(0, int(outside)),
                    },
                ),
                self._clock(),
            )

    def cancel(self, scope: Scope, assignment_id: str, *, actor: str) -> bool:
        """Cancel an assignment in any state but cancelled, by its ID alone,
        with its record. False when it already was. Final: a cancelled
        assignment is not approved, and it gives its checkout back. Raises
        :class:`StorageError` when there is no such assignment."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            if state is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            if (
                readable_version(self._database, connection) >= _INTENT_VERSION
                and connection.execute(_SQL_INTENT, key).fetchone()
            ):
                raise StorageError(_PARTIAL)
            changed = connection.execute(_SQL_CANCEL, (_stamp(now), actor, *key)).rowcount
            if changed != 1:
                return False
            before, repo = _shown(state[0]), _shown(state[1])
            if (
                before == "reviewing"
                and readable_version(self._database, connection) >= REVIEWS_VERSION
            ):
                # The review ends with the assignment, in this write: its
                # row says so, instead of "queued or running" for ever
                # (18.12, L5). The reviewer's task stays the queue's, as
                # every stage's task does after a cancel: a worker that
                # claims it does not run it.
                _end_review(self._database, connection, scope, assignment_id, "cancelled", "", now)
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_ASSIGNMENT_CANCELLED,
                    actor=actor,
                    # Read from a row that may not be valid: only what has
                    # the shape of a name goes into the record.
                    data={
                        "assignment": (
                            assignment_id
                            if _ASSIGNMENT_ID.fullmatch(assignment_id)
                            else "(not an id)"
                        ),
                        "repo": repo if _NAME.fullmatch(repo) else "(not a name)",
                        "was": before if before in _STATES else "(not a status)",
                    },
                ),
                now,
            )
            return True

    # ================================================================ the change set
    def list_changes(self, scope: Scope, assignment_id: str) -> tuple[Change | InvalidRow, ...]:
        """The rows of one assignment's change set, in the order they were
        written. A row that can't be read is listed as not valid, and does
        not hide the others. A database from before migration 16 has none."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=False) as connection:
            if readable_version(self._database, connection) < CHANGES_VERSION:
                return ()
            rows = connection.execute(_SQL_LIST_CHANGES, (*key, MAX_LIST_LIMIT)).fetchall()
            pending = (
                connection.execute(_SQL_INTENT, key).fetchone()
                if readable_version(self._database, connection) >= _INTENT_VERSION
                else None
            )
        changes = tuple(_stored_change(assignment_id, row) for row in rows)
        if pending:
            try:
                paths = [item.path for item in _decode_batch(pending[1])]
            except (ValueError, TypeError):
                paths = ["unknown"]
            return (*changes, *(InvalidRow(id=path, status="partial") for path in paths))
        return changes

    def record_write(
        self,
        scope: Scope,
        assignment_id: str,
        write: PendingWrite,
        *,
        apply: Callable[[], None],
        read: Callable[[str], bytes | None],
        remaining: Sequence[tuple[PendingWrite, Callable[[], None]]] = (),
    ) -> WriteAnswer:
        """Persist one complete intent, then publish under a second write lock.

        Recheck authority and bounds under both locks. The batch identifier
        fences a writer if reconciliation ran between the transactions.
        Only the final commit removes the intent alongside the rows and audit.
        """
        key = (scope.user_id, scope.workspace_id, assignment_id)
        batch = ((write, apply), *remaining)
        writes = [item for item, _ in batch]
        batch_id = uuid.uuid4().hex

        def refuse(connection: Connection, exc: FileRefused, *, partial: bool) -> WriteAnswer:
            reason = exc.reason or "write_failed"
            _record_refusal(
                self._database,
                connection,
                scope,
                assignment_id,
                reason,
                FORGE_ACTOR,
                self._clock(),
                what=WRITE_TOOL,
                task_id=write.task_id,
                execution_id=write.execution_id,
            )
            return WriteAnswer(
                accepted=False,
                reason=reason,
                partial=partial,
                message=_PARTIAL if partial else exc.message,
            )

        with self._database.transaction(write=True) as connection:
            if (
                not _ASSIGNMENT_ID.fullmatch(assignment_id)
                or connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone() is None
            ):
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            if connection.execute(_SQL_INTENT, key).fetchone():
                return refuse(connection, FileRefused("state", _PARTIAL), partial=True)
            try:
                self._preview(connection, scope, assignment_id, writes, recovering=False)
            except FileRefused as exc:
                return refuse(connection, exc, partial=False)
            connection.execute(
                _SQL_BEGIN_INTENT,
                (*key, batch_id, json.dumps([item.model_dump(mode="json") for item in writes])),
            )

        with self._database.transaction(write=True) as connection:
            row = connection.execute(_SQL_INTENT, key).fetchone()
            if not row or row[0] != batch_id.encode():
                return refuse(connection, FileRefused("state", "write superseded"), partial=True)
            attempted = False
            try:
                with self._database.step(connection):
                    now = self._clock()
                    for item in writes:
                        answer = self._write(connection, scope, assignment_id, item, now)
                    for index, (_, publish) in enumerate(batch):
                        attempted = True
                        try:
                            publish()
                        except FileRefused as exc:
                            # Descriptor preconditions fail before mutation.
                            if index == 0 and exc.reason in {"hash_mismatch", "link"}:
                                attempted = False
                            raise
                    if not all(_matches(item, read(item.path)) for item in writes):
                        raise FileRefused("write_failed", _PARTIAL)
                    connection.execute(_SQL_END_INTENT, key)
                return answer
            except FileRefused as exc:
                failure = exc
            except OSError:
                failure = FileRefused("write_failed", "the file could not be written")
            except StorageError:
                failure = FileRefused("failed", "the write could not be recorded")

            # A failed overwrite may have restored the original. A new file
            # may instead be empty or torn. Never guess from the exception.
            partial = attempted
            if attempted:
                try:
                    partial = not all(_original(item, read(item.path)) for item in writes)
                except (FileRefused, OSError):
                    partial = True
            if not partial:
                connection.execute(_SQL_END_INTENT, key)
            return refuse(connection, failure, partial=partial)

    def _preview(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        writes: list[PendingWrite],
        *,
        recovering: bool,
    ) -> None:
        if not 0 < len(writes) <= MAX_WRITES or len({w.path for w in writes}) != len(writes):
            raise FileRefused("invalid", "invalid write batch")
        projected: list[PendingWrite] = []
        for item in writes:
            if (item.task_id, item.execution_id) != (writes[0].task_id, writes[0].execution_id):
                raise FileRefused("invalid", "inconsistent write batch")
            self._write(
                connection,
                scope,
                assignment_id,
                item,
                self._clock(),
                recovering=recovering,
                preview=projected,
            )
            projected.append(item)

    def reconcile(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        checkout: str,
        read: Callable[[str], bytes | None],
        actor: str = FORGE_ACTOR,
    ) -> bool:
        """Resolve an interruption without ever publishing checkout bytes.

        Recover facts even after loss of the writer lease. All untouched
        means discard, all published means commit exactly once. Otherwise
        keep the entire intent and require inspection.

        What it asks is whether the stored batch and the checkout can be
        trusted as a record (the batch decodes, belongs to this approval
        and task, stays inside the approval's paths and bounds, and every
        file is either as it was or as intended). It does not ask whether
        a write would be allowed now: it makes none. A batch it resolves
        leaves ``forge.batch.reconciled`` with ``actor``, in the same
        write. One it can't resolve is left as it is: a person inspects
        the files, and :meth:`abandon_batch` is the way out.
        """
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            row = connection.execute(_SQL_INTENT, key).fetchone()
            if row is None:
                return True
            try:
                writes = _decode_batch(row[1])
                self._preview(connection, scope, assignment_id, writes, recovering=True)
                if any(item.checkout != checkout for item in writes):
                    return False
                assignment = _existing(connection, scope, assignment_id)
                approval = assignment.approval
                if approval is None:
                    return False
                # Include prior writes on other paths. A batch cannot make
                # an already inconsistent change set whole.
                latest: dict[str, Change] = {}
                for stored in connection.execute(_SQL_LIST_CHANGES, (*key, MAX_LIST_LIMIT)):
                    change = _stored_change(assignment_id, stored)
                    if not isinstance(change, Change) or write_refusal(approval, change.path):
                        return False
                    latest[change.path] = change
                for item in writes:
                    latest.pop(item.path, None)
                if any(not _matches(c, read(c.path)) for c in latest.values()):
                    return False
                observed = [(item, read(item.path)) for item in writes]
                published = all(_matches(item, data) for item, data in observed)
                if not published and not all(_original(item, data) for item, data in observed):
                    return False
            except (FileRefused, OSError, ValueError, TypeError):
                return False
            now = self._clock()
            if published:
                for item in writes:
                    self._write(connection, scope, assignment_id, item, now, recovering=True)
            connection.execute(_SQL_END_INTENT, key)
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_BATCH_RECONCILED,
                    actor=actor,
                    data={
                        "assignment": assignment_id,
                        "repo": assignment.repo,
                        "outcome": "recorded" if published else "discarded",
                        "files": len(writes),
                    },
                ),
                now,
            )
            return True

    def abandon_batch(
        self, scope: Scope, assignment_id: str, *, actor: str, confirmation: str
    ) -> int | None:
        """End an interrupted write batch that :meth:`reconcile` can't
        resolve, with its record, in one write (ADR-0029, amendment).
        Returns how many files the batch named (0 for one that can't be
        decoded), or None when no batch is pending. Raises
        :class:`StorageError` when there is no such assignment.

        **No file is read, written or removed.** The stored batch is
        cleared, and an assignment that was still in a stage fails: its
        checkout may now hold bytes no row of the change set explains, so
        nothing more is written, reviewed or pushed for it. What is left
        for a person is to look at the checkout and cancel the assignment,
        which gives the checkout back.

        A decision, not a repair: only the command line calls this, after
        a person at a terminal said yes. A writer that is between its two
        transactions when this runs finds its batch gone and writes
        nothing (the same fence as for :meth:`reconcile`)."""
        key = (scope.user_id, scope.workspace_id, assignment_id)
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
            if state is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            if readable_version(self._database, connection) < _INTENT_VERSION:
                return None
            row = connection.execute(_SQL_INTENT, key).fetchone()
            if row is None:
                return None
            try:
                files, decoded = len(_decode_batch(row[1])), True
            except (ValueError, TypeError):
                files, decoded = 0, False
            before, repo = _shown(state[0]), _shown(state[1])
            failed = (
                before in STAGE_ROLE and connection.execute(_SQL_STAGE_FAILED, key).rowcount == 1
            )
            if (
                failed
                and before == "reviewing"
                and readable_version(self._database, connection) >= REVIEWS_VERSION
            ):
                _end_review(self._database, connection, scope, assignment_id, "invalid", "", now)
            connection.execute(_SQL_END_INTENT, key)
            named = {
                "assignment": (
                    assignment_id if _ASSIGNMENT_ID.fullmatch(assignment_id) else "(not an id)"
                ),
                "repo": repo if _NAME.fullmatch(repo) else "(not a name)",
            }
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_BATCH_ABANDONED,
                    actor=actor,
                    data={
                        **named,
                        "was": before if before in _STATES else "(not a status)",
                        "files": files,
                        "decoded": decoded,
                        "confirmation": confirmation,
                    },
                ),
                now,
            )
            if failed:
                append_record(
                    connection,
                    scope,
                    AuditEntry(
                        type=FORGE_STAGE_FAILED,
                        actor=FORGE_ACTOR,
                        data={**named, "stage": before, "reason": "invalid"},
                    ),
                    now,
                )
            return files

    def _write(
        self,
        connection: Connection,
        scope: Scope,
        assignment_id: str,
        write: PendingWrite,
        now: datetime,
        *,
        recovering: bool = False,
        preview: list[PendingWrite] | None = None,
    ) -> WriteAnswer:
        what = f"assignment {assignment_id}"
        try:
            assignment = _existing(connection, scope, assignment_id)
        except StorageError as exc:
            raise FileRefused("invalid", f"the stored {what} can't be read") from exc
        approval = assignment.approval
        recover_failed = recovering and assignment.status == "failed"
        if (assignment.status not in WRITABLE_STATES and not recover_failed) or approval is None:
            raise FileRefused(
                "state", f"{what} is {assignment.status}: nothing is written for it (any more)"
            )
        if write.checkout != approval.checkout:
            raise FileRefused("state", f"{what} was approved for another checkout")
        if approval.sandbox and not recovering:
            # Decision 98, as `why_not_open` asks it for a read: asked only
            # for an assignment approved as the sandbox's, so that nothing
            # changes for any other.
            #
            # Not asked by recovery (ADR-0029, amendment). The mark is
            # permission to go on writing, and recovery writes no file: it
            # records what a write that was allowed when it began left
            # behind, or drops it. A mark cleared meanwhile still stops the
            # next run and the push. Asking here made a cleared mark the
            # one state in which an interrupted batch could be neither
            # recovered nor cancelled.
            try:
                repo = _get_repo(connection, scope, assignment.repo)
            except StorageError as exc:
                raise FileRefused(
                    "invalid", f"the stored repository of {what} can't be read"
                ) from exc
            if sandbox_withdrawn(repo, approval):
                raise FileRefused("state", f"{what} {SANDBOX_CLEARED}")
        # Nothing is written before the checkout was read again and found
        # at the approved commit (section 16.11, L3): the mark is the
        # store's own row, set by ``check_base``, not something a tool says.
        try:
            stage = _get_stage(connection, scope, assignment_id, "working")
        except StorageError as exc:
            raise FileRefused(
                "invalid", f"the stored working stage of {what} can't be read"
            ) from exc
        if stage is None or stage.checked_at is None:
            raise FileRefused(
                "state",
                f"the checkout of {what} was not read again and found at the approved commit: "
                "nothing is written for it before that",
            )
        # And only for the run that look was for (review L1): the stage's
        # own task, still held under the lease the queue gave this run. A
        # tool built for another task, or kept by a run that is over,
        # writes nothing.
        if recovering and stage.task_id != write.task_id:
            raise FileRefused("invalid", "the batch belongs to another task")
        if not recovering:
            try:
                stale = _run_refusal(
                    connection, scope, assignment_id, "working", write.task_id, write.lease_token
                )
            except StorageError as exc:
                raise FileRefused("invalid", f"the stored task of {what} can't be read") from exc
            if stale is not None:
                raise FileRefused(*stale)
        # Asked again here, from the stored approval and today's built-in
        # lists: whatever the tool checked, no row names a path that is
        # not writable.
        refused = write_refusal(approval, write.path)
        if refused is not None:
            raise FileRefused(*refused)
        bounds = approval.narrowed()
        if write.after_bytes > bounds.max_file_bytes:
            raise FileRefused(
                "bound", f"a file is at most {bounds.max_file_bytes} bytes ({write.after_bytes})"
            )
        if (
            write.before_text is not None
            and len(write.before_text.encode("utf-8")) > MAX_FILE_BYTES
        ):
            raise FileRefused("bound", f"a file of more than {MAX_FILE_BYTES} bytes is not changed")
        key = (scope.user_id, scope.workspace_id, assignment_id)
        rows = connection.execute(_SQL_CHANGE_SIZES, key).fetchall()
        # Each path's last row: the hash it left, and its size.
        latest: dict[str, tuple[str, int]] = {}
        highest = 0
        try:
            for row in rows:
                number, path, after, size = _cells(row)
                highest = max(highest, int(number or ""))
                latest[path or ""] = (after or "", int(size or ""))
        except ValueError as exc:
            # The bounds can't be worked out from rows that can't be read.
            # This stops this assignment's writes and nothing else.
            raise FileRefused(
                "invalid",
                f"the change set of {what} has a row that can't be read: nothing more is "
                "written for it",
            ) from exc
        for earlier in preview or ():
            highest += 1
            latest[earlier.path] = (earlier.after_sha256, earlier.after_bytes)
        if len(rows) >= MAX_WRITES or highest >= MAX_WRITES:
            raise FileRefused("bound", f"{what} has made its {MAX_WRITES} writes")
        last = latest.get(write.path)
        if last is None and len(latest) >= bounds.max_files:
            raise FileRefused(
                "bound", f"{what} already changes {bounds.max_files} files: that is the most"
            )
        if last is not None and last[0] != write.before_sha256:
            raise FileRefused(
                "hash_mismatch",
                "the file is not as this assignment's last write left it: it was changed "
                "outside the change set. Nothing was written",
            )
        latest[write.path] = (write.after_sha256, write.after_bytes)
        total = sum(size for _hash, size in latest.values())
        if total > bounds.max_total_bytes:
            raise FileRefused(
                "bound",
                f"the files {what} changes would be {total} bytes together: the most is "
                f"{bounds.max_total_bytes}",
            )
        if preview is not None:
            return WriteAnswer(accepted=True)
        seq = highest + 1
        connection.execute(
            _SQL_INSERT_CHANGE,
            (
                *key,
                seq,
                write.path,
                write.before_sha256,
                write.after_sha256,
                write.after_bytes,
                # What the diff starts from: kept with the path's first row.
                write.before_text if last is None else None,
                write.task_id,
                write.execution_id,
                _stamp(now),
            ),
        )
        append_record(
            connection,
            scope,
            AuditEntry(
                type=FORGE_FILE_WRITTEN,
                actor=FORGE_ACTOR,
                execution_id=write.execution_id or NO_EXECUTION,
                data={
                    "assignment": assignment_id,
                    "repo": assignment.repo,
                    "seq": seq,
                    "created": write.before_text is None,
                    "bytes": write.after_bytes,
                    "files": len(latest),
                    "total_bytes": total,
                    "before_sha256": write.before_sha256,
                    "after_sha256": write.after_sha256,
                    **({"task": write.task_id} if write.task_id else {}),
                    **(
                        {}
                        if self._digest_key is None
                        else {"path_hmac_sha256": path_hmac(self._digest_key, write.path)}
                    ),
                },
            ),
            now,
        )
        return WriteAnswer(accepted=True, seq=seq, files=len(latest), total_bytes=total)

    def record_tool_refusal(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        tool: str,
        reason: ToolRefusal,
        task_id: str = "",
        execution_id: str = "",
    ) -> None:
        """Leave ``forge.refused`` for a call a file tool refused before it
        reached :meth:`record_write` (:class:`~vanthor.memory.forge.Changes`).
        Only a tool's name and a reason from the fixed sets go in, and only
        for an assignment that exists. Changes no row."""
        if (
            tool not in FILE_TOOLS
            or reason not in TOOL_REFUSALS
            or _ASSIGNMENT_ID.fullmatch(assignment_id) is None
        ):
            return
        with self._database.transaction(write=True) as connection:
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None:
                return
            _record_refusal(
                self._database,
                connection,
                scope,
                assignment_id,
                reason,
                FORGE_ACTOR,
                self._clock(),
                what=tool,
                task_id=task_id,
                execution_id=execution_id,
            )

    def record_export(
        self,
        scope: Scope,
        assignment_id: str,
        *,
        patch_sha256: str,
        files: int,
        patch_bytes: int,
        actor: str,
        apply: Callable[[], None],
    ) -> None:
        """Record that a person exported the change set as a patch file,
        and let ``apply`` write that file, in one step: no record of an
        export that wrote nothing. The record holds the SHA-256 of the
        patch and counts, never where the file is. Raises
        :class:`StorageError` when the file could not be written (a
        ``forge.refused`` record says so) or there is no such assignment."""
        if _HASH.fullmatch(patch_sha256) is None:
            raise StorageError("a patch is named by the 64 characters of its sha256")
        failure: FileRefused | None = None
        with self._database.transaction(write=True) as connection:
            now = self._clock()
            state = connection.execute(
                _SQL_ASSIGNMENT_STATE, (scope.user_id, scope.workspace_id, assignment_id)
            ).fetchone()
            if state is None or _ASSIGNMENT_ID.fullmatch(assignment_id) is None:
                raise StorageError(f"there is no assignment {assignment_id} for {scope}")
            try:
                with self._database.step(connection):
                    append_record(
                        connection,
                        scope,
                        AuditEntry(
                            type=FORGE_PATCH_EXPORTED,
                            actor=actor,
                            data={
                                "assignment": assignment_id,
                                "files": files,
                                "bytes": patch_bytes,
                                "patch_sha256": patch_sha256,
                            },
                        ),
                        now,
                    )
                    apply()
            except FileRefused as exc:
                failure = exc
            except OSError:
                failure = FileRefused("write_failed", "the patch file could not be written")
            if failure is not None:
                _record_refusal(
                    self._database,
                    connection,
                    scope,
                    assignment_id,
                    "write_failed",
                    actor,
                    now,
                    what="export",
                )
        if failure is not None:
            raise StorageError(failure.message)


def has_forge_tables(path: Path) -> bool:
    """Whether the database at ``path`` exists and has the forge tables.
    Changes nothing, and can't: the file is opened for reading only (ADR-0024,
    decision 63). A reader treats a missing or older database as empty."""
    if not path.is_file():
        return False
    database = SQLiteDatabase(path, label="forge database", read_only=True)
    with database.transaction(write=False) as connection:
        return connection.execute(_SQL_TABLE_EXISTS, ("forge_assignments",)).fetchone() is not None


def _check_limit(limit: int) -> None:
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIST_LIMIT}")


def _role_names(named: tuple[tuple[str, str], ...]) -> dict[str, object]:
    return {role: agent for role, agent in named if agent}


def _provenance(assignment: Assignment) -> dict[str, object]:
    """What an audit record names of an assignment: IDs and agents' names."""
    return {
        "assignment": assignment.id,
        "repo": assignment.repo,
        **_role_names(assignment.config.roles.named()),
        **(
            {}
            if assignment.config.cost_limit is None
            else {"cost_limit": str(assignment.config.cost_limit)}
        ),
    }


def _requirement_digest(digest_key: bytes | None, text: str) -> dict[str, object]:
    if digest_key is None:
        return {}
    return {"requirement_hmac_sha256": requirement_hmac(digest_key, text)}


def _record_refusal(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    assignment_id: str,
    reason: RefusalReason | ToolRefusal,
    actor: str,
    now: datetime,
    *,
    what: str = "approve",
    task_id: str = "",
    execution_id: str = "",
) -> None:
    """Append ``forge.refused`` in a step of its own, after the step it is
    about was undone. If even that can't be written, the refusal still
    reaches whoever asked: the caller raises or answers it. ``what`` is
    ``approve``, ``export`` or a file tool's name."""
    try:
        with database.step(connection):
            append_record(
                connection,
                scope,
                AuditEntry(
                    type=FORGE_REFUSED,
                    actor=actor,
                    execution_id=execution_id or NO_EXECUTION,
                    data={
                        "assignment": assignment_id,
                        "what": what,
                        "reason": reason,
                        **({"task": task_id} if _TASK_ID.fullmatch(task_id) else {}),
                    },
                ),
                now,
            )
    except StorageError:
        pass


def _coder_runs(connection: Connection, scope: Scope, now: datetime) -> int:
    """How many ``forge.coder_process.started`` records the user of
    ``scope`` has on the UTC day of ``now``, in every workspace. The audit
    log is append-only, so the count can't be lowered by anything VANTHOR
    does."""
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    row = connection.execute(
        _SQL_CODER_RUNS,
        (scope.user_id, FORGE_CODER_STARTED, day.isoformat()),
    ).fetchone()
    return int(row[0]) if row else 0


def _run_refusal(
    connection: Connection,
    scope: Scope,
    assignment_id: str,
    stage_name: StageName,
    task_id: str,
    lease_token: str,
) -> tuple[ToolRefusal, str] | None:
    """Why the run that holds ``lease_token`` for ``task_id`` is not the
    run the stage's tools work for, or None. Three things, all from stored
    rows: the task is the one the stage was queued with, it is still
    running under that lease (the queue's fencing token, as ``delegate``
    is bound), and the checkout was read again for exactly this run of
    it. Raises :class:`StorageError` for a row that can't be read."""
    what = f"assignment {assignment_id}"
    stage = _get_stage(connection, scope, assignment_id, stage_name)
    if stage is None or not task_id or stage.task_id != task_id:
        return "state", f"this is not the task of the {stage_name} stage of {what}"
    if _held(connection, scope, task_id, lease_token) is None:
        return (
            "state",
            f"the run that held the {stage_name} task of {what} is over, or its claim was "
            "lost: nothing more is read or written by it",
        )
    task = _get_task(connection, scope, task_id)
    if task is None or stage.checked_at is None or stage.checked_run != task.runs:
        return (
            "state",
            f"the checkout of {what} was not read again and found at the approved commit "
            "for this run",
        )
    return None


def _end_review(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    assignment_id: str,
    why: ReviewSkip,
    detail: str,
    now: datetime,
) -> None:
    """Write the ending ``none`` of an assignment's review, in a step of
    its own inside the caller's write: for an assignment that leaves
    ``reviewing`` some other way than by its review (a cancel, the cost
    limit). So `forge show` never says "queued or running" about a review
    that is over (18.12, L5). A review that has an ending keeps it, and a
    row that can't be written stops nothing."""
    try:
        with database.step(connection):
            connection.execute(
                _SQL_REVIEW_NONE,
                (why, detail, _stamp(now), scope.user_id, scope.workspace_id, assignment_id),
            )
    except StorageError:
        pass


def _fail_refused(
    database: SQLiteDatabase,
    connection: Connection,
    scope: Scope,
    assignment_id: str,
    task_id: str,
    reason: str,
    now: datetime,
) -> bool:
    """Move an assignment to ``failed`` because the task of the stage it
    is in was claimed and not run, with ``forge.stage.failed``. Only if
    ``task_id`` is that stage's task: a refusal about any other task
    changes no assignment, and neither does ``stage_closed``. Inside the
    caller's transaction."""
    if reason == "stage_closed":
        # "This is not the run of that stage": about the task, and no
        # reason to end an assignment that may be running as it should.
        return False
    key = (scope.user_id, scope.workspace_id, assignment_id)
    state = connection.execute(_SQL_ASSIGNMENT_STATE, key).fetchone()
    if state is None:
        return False
    status, repo = _shown(state[0]), _shown(state[1])
    if status not in STAGE_ROLE:
        return False
    if status == "reviewing" and reason != "cost_limit":
        # A review that could not be made holds nothing back (ADR-0021,
        # decision 36): the task ends as refused, and the store then ends
        # the review without a verdict (``_settle_review``). Only the cost
        # limit fails an assignment in its review too.
        return False
    row = connection.execute(
        _SQL_STAGE_OF_TASK, (scope.user_id, scope.workspace_id, task_id)
    ).fetchone()
    if row is None or (_shown(row[0]), _shown(row[1])) != (assignment_id, status):
        return False
    if connection.execute(_SQL_STAGE_FAILED, key).rowcount != 1:  # pragma: no cover
        return False
    if status == "reviewing":
        # Its review is over too, and says so (18.12, L5).
        _end_review(database, connection, scope, assignment_id, "run_refused", reason, now)
    append_record(
        connection,
        scope,
        AuditEntry(
            type=FORGE_STAGE_FAILED,
            actor=FORGE_ACTOR,
            data={
                "assignment": assignment_id,
                "repo": repo if _NAME.fullmatch(repo) else "(not a name)",
                "stage": status,
                # The cost limit has a word of its own: it is not about
                # this run, and the same word ends an assignment wherever
                # the limit is found reached.
                **(
                    {"reason": "cost_limit"}
                    if reason == "cost_limit"
                    else {"reason": "run_refused", "refused": reason}
                ),
                **({"task": task_id} if _TASK_ID.fullmatch(task_id) else {}),
            },
        ),
        now,
    )
    return True


def _limit_reached(connection: Connection, scope: Scope, assignment_id: str) -> bool:
    """Whether the assignment has a cost limit and what its **settled**
    runs were charged has reached it, from stored rows. A reservation
    that was not settled reaches nothing, whether its run is alive or
    dead (18.12, M1): it can keep a run waiting, and never fails an
    assignment. A look that labels and saves a claim: a row it can't read
    is "not reached", and the reservation, which decides, then refuses the
    run or fails closed."""
    try:
        assignment = _get_assignment(connection, scope, assignment_id)
        limit = None if assignment is None else assignment.config.cost_limit
        if limit is None:
            return False
        return limit_reached(limit, assignment_charged(connection, scope, assignment_id))
    except StorageError:
        return False


def _spent_out(connection: Connection, scope: Scope, assignment_id: str, task: TaskRecord) -> bool:
    """Whether a stage's task that failed did so because the assignment
    has nothing left: the ledger refused its run because what was spent
    had reached the limit, or what was spent reaches it now (a run that
    was stopped at what was left, and settled)."""
    return task.error_code == _COST_CODE or _limit_reached(connection, scope, assignment_id)


def _who_reviews(
    connection: Connection, scope: Scope, assignment_id: str, work: TaskRecord
) -> tuple[ReviewSkip, str, AgentRecord | None]:
    """The agent that reviews the change the task ``work`` wrote, or why
    there is none: a word, the name the assignment gives, and the agent.
    Read from stored rows under the write lock, now, when the work is
    over: the three rules of ADR-0021, section 17.3, for an assignment.

    * Never the agent that did the work (the coder the assignment names,
      and the agent the completed task was run by, which is read from the
      task and not believed from the assignment).
    * Never the agent that asked for it: here the planner, whose plan the
      coder carried out, by name and by the agent of the planning task.
    * Never one that is gone or switched off."""
    try:
        assignment = _get_assignment(connection, scope, assignment_id)
        planning = _get_stage(connection, scope, assignment_id, "planning")
        planner_task = None if planning is None else _get_task(connection, scope, planning.task_id)
    except StorageError:
        return "invalid", "", None
    if assignment is None:
        return "invalid", "", None
    roles = assignment.config.roles
    name = roles.reviewer
    involved = {
        roles.planner,
        roles.coder,
        work.agent_id,
        "" if planner_task is None else planner_task.agent_id,
    }
    if not name or name in involved:
        return "not_independent", name, None
    try:
        reviewer = _get_agent(connection, scope, name)
    except StorageError:
        return "invalid", name, None
    if reviewer is None or reviewer.status != "enabled":
        return "reviewer_unavailable", name, None
    if chain_count(connection, scope, work.chain_root or work.id) >= MAX_CHAIN_TASKS:
        return "chain_limit", name, None
    return "failed", name, reviewer


def _get_review(connection: Connection, scope: Scope, assignment_id: str) -> Review | None:
    row = connection.execute(
        _SQL_GET_REVIEW, (scope.user_id, scope.workspace_id, assignment_id)
    ).fetchone()
    if row is None:
        return None
    what = f"the stored review of assignment {assignment_id}"
    try:
        cells = _cells(tuple(row))
        outcome = cells[3] or "pending"
        why = cells[8] or ""
        if why and why not in REVIEW_SKIPS:
            raise ValueError(why)
        return Review(
            assignment_id=assignment_id,
            reviewer=cells[0] or "",
            task_id=cells[1] or "",
            work_task_id=cells[2] or "",
            outcome=outcome,  # type: ignore[arg-type]  # validated by the model
            verdict=cells[4] or None,  # type: ignore[arg-type]
            parsed=int(cells[5] or "0") == 1,
            fully_shown=int(cells[6] or "0") == 1,
            reason=cells[7] or "",
            why_none=why,
            detail=cells[9] or "",
            shown_run=int(cells[10] or "0"),
            shown_files=int(cells[11] or "0"),
            total_files=int(cells[12] or "0"),
            shown_chars=int(cells[13] or "0"),
            shown_sha256=cells[14] or "",
            created_at=_moment(cells[15], what),
            settled_at=_optional_moment(cells[16], what),
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _get_remote(connection: Connection, scope: Scope, name: str) -> Remote | None:
    row = connection.execute(_SQL_GET_REMOTE, (scope.user_id, scope.workspace_id, name)).fetchone()
    if row is None:
        return None
    what = f"the stored GitHub link of repository {name}"
    try:
        cells = _cells(tuple(row))
        return Remote(
            repo=name,
            repo_revision=cells[0],  # type: ignore[arg-type]  # validated by the model
            owner=cells[1],  # type: ignore[arg-type]
            name=cells[2],  # type: ignore[arg-type]
            token_env=cells[3],  # type: ignore[arg-type]
            status=cells[4],  # type: ignore[arg-type]
            created_at=_moment(cells[5], what),
            updated_at=_moment(cells[6], what),
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _get_push(connection: Connection, scope: Scope, assignment_id: str) -> Push | None:
    row = connection.execute(
        _SQL_GET_PUSH, (scope.user_id, scope.workspace_id, assignment_id)
    ).fetchone()
    if row is None:
        return None
    what = f"the stored push of assignment {assignment_id}"
    try:
        cells = _cells(tuple(row))
        return Push(
            assignment_id=assignment_id,
            status=cells[0],  # type: ignore[arg-type]  # validated by the model
            remote=cells[1],  # type: ignore[arg-type]
            branch=cells[2],  # type: ignore[arg-type]
            base_commit=cells[3],  # type: ignore[arg-type]
            base_branch=cells[4],  # type: ignore[arg-type]
            patch_sha256=cells[5],  # type: ignore[arg-type]
            files=int(cells[6] or ""),
            verdict_shown=cells[7] or "",
            sent_sha256=cells[8],  # type: ignore[arg-type]
            attempts=int(cells[9] or ""),
            last_failure=cells[10] or "",
            commit=cells[11] or "",
            pull_number=int(cells[12] or "0"),
            pull_draft=int(cells[13] or "0") == 1,
            pull_opened=int(cells[14] or "0") == 1,
            started_at=_moment(cells[15], what),
            finished_at=_optional_moment(cells[16], what),
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _queue_stage(
    connection: Connection,
    scope: Scope,
    assignment: Assignment | str,
    stage: StageName,
    agent: AgentRecord,
    objective: str,
    actor: str,
    now: datetime,
    *,
    reviews: TaskRecord | None = None,
    again: bool = False,
) -> str:
    """Queue the one task of a stage and store the stage's row, inside the
    caller's step. ``again`` (slice 6, a fix round): the stage's row is
    there from the round before, and is written over with the new task.
    The task is a row like every other (``insert_task``,
    with ``task.enqueued``), for the agent the assignment names for the
    stage: queued by the person whose command approves, or (``reviews``,
    slice 4) by the harness in the chain of the task under review. The one
    place a stage's row is made. Returns the task's ID."""
    if isinstance(assignment, str):
        # The review: who reviews was read from stored rows by the caller
        # (`_who_reviews`), which has no `Assignment` to hand over.
        assignment_id = assignment
    else:
        assignment_id = assignment.id
        if agent.id != getattr(assignment.config.roles, STAGE_ROLE[stage]):  # pragma: no cover
            raise ForgeRefused("invalid", f"agent {agent.id} is not the {STAGE_ROLE[stage]}")
    try:
        check_objective(objective)
    except StorageError as exc:
        raise ForgeRefused(
            "invalid", f"the task of assignment {assignment_id} could not be worded: {exc.message}"
        ) from exc
    if reviews is None:
        task_id = insert_task(connection, scope, agent, objective, now=now, actor=actor)
    else:
        task_id = insert_task(
            connection,
            scope,
            agent,
            objective,
            now=now,
            actor=actor,
            delegated_by=reviews,
            delegation={"reviews_assignment": assignment_id, "reviews_task": reviews.id},
        )
    where = (scope.user_id, scope.workspace_id, assignment_id, stage)
    if again:
        values = (task_id, _stamp(now), agent.revision, *where)
        if connection.execute(_SQL_STAGE_AGAIN, values).rowcount != 1:
            raise ForgeRefused(
                "invalid", f"assignment {assignment_id} has no {stage} stage to go on from"
            )
        return task_id
    connection.execute(_SQL_INSERT_STAGE, (*where, task_id, _stamp(now), agent.revision))
    return task_id


def _write_review(
    connection: Connection, key: tuple[str, str, str], values: tuple[object, ...], *, again: bool
) -> None:
    """Write a review's row: the reviewer, its task, the work's task, the
    token, the outcome, why there is none, and the two moments. Inserted,
    or (``again``: a fix round) written over the row of the review before
    it, if there is one."""
    reviewer, task_id, work_task, token, outcome, why, created, settled = values
    if again and connection.execute(_SQL_GET_REVIEW, key).fetchone() is not None:
        written = connection.execute(
            _SQL_REVIEW_AGAIN,
            (reviewer, task_id, work_task, token, outcome, why, created, settled, *key, work_task),
        ).rowcount
        if written != 1:
            raise StorageError(f"the review of assignment {key[2]} could not be written again")
        return
    connection.execute(
        _SQL_INSERT_REVIEW,
        (*key, reviewer, task_id, work_task, token, outcome, why, created, settled),
    )


def _rounds(connection: Connection, scope: Scope, assignment_id: str) -> tuple[FixRound, ...]:
    """The fix rounds of an assignment, oldest first. None in a database
    from before migration 20. Raises :class:`StorageError` for a row that
    can't be read."""
    if connection.execute(_SQL_TABLE_EXISTS, ("forge_rounds",)).fetchone() is None:
        return ()
    rows = connection.execute(
        _SQL_LIST_ROUNDS, (scope.user_id, scope.workspace_id, assignment_id, MAX_FIX_ROUNDS + 1)
    ).fetchall()
    what = f"a stored fix round of assignment {assignment_id}"
    found = []
    try:
        for row in rows:
            cells = _cells(tuple(row))
            found.append(
                FixRound(
                    assignment_id=assignment_id,
                    round=int(cells[0] or ""),
                    parent_commit=cells[1],  # type: ignore[arg-type]  # validated by the model
                    pull_number=int(cells[2] or ""),
                    failure_sha256=cells[3],  # type: ignore[arg-type]
                    task_id=cells[4],  # type: ignore[arg-type]
                    pushed_commit=cells[5] or "",
                    created_at=_moment(cells[6], what),
                    created_by=cells[7] or "",
                )
            )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc
    if [one.round for one in found] != list(range(1, len(found) + 1)):
        raise StorageError(f"the stored fix rounds of assignment {assignment_id} are not valid")
    return tuple(found)


def _open_round(rounds: tuple[FixRound, ...]) -> FixRound | None:
    """The fix round that was started and not pushed yet, or None."""
    return rounds[-1] if rounds and not rounds[-1].pushed_commit else None


def _fix_wrote_nothing(
    connection: Connection, scope: Scope, assignment_id: str, task_id: str
) -> bool:
    """Whether ``task_id`` is the coder's task of a fix round and wrote no
    row of the change set. A row that can't be read is "it wrote": what
    follows (the review, the push's own comparison) still decides."""
    try:
        if not any(one.task_id == task_id for one in _rounds(connection, scope, assignment_id)):
            return False
    except StorageError:
        return False
    row = connection.execute(
        _SQL_TASK_WROTE, (scope.user_id, scope.workspace_id, assignment_id, task_id)
    ).fetchone()
    return row is not None and int(row[0]) == 0


def _get_checks(connection: Connection, scope: Scope, assignment_id: str) -> Checks | None:
    row = connection.execute(
        _SQL_GET_CHECKS, (scope.user_id, scope.workspace_id, assignment_id)
    ).fetchone()
    if row is None:
        return None
    what = f"the stored CI result of assignment {assignment_id}"
    try:
        cells = _cells(tuple(row))
        return Checks(
            assignment_id=assignment_id,
            round=int(cells[0] or ""),
            commit=cells[1],  # type: ignore[arg-type]  # validated by the model
            outcome=cells[2],  # type: ignore[arg-type]
            runs=int(cells[3] or "0"),
            failed_runs=int(cells[4] or "0"),
            pending_runs=int(cells[5] or "0"),
            failed_jobs=int(cells[6] or "0"),
            pull_state=cells[7] or "unknown",  # type: ignore[arg-type]
            branch_state=cells[8] or "same",  # type: ignore[arg-type]
            failure=cells[9] or "",
            failure_sha256=cells[10] or "",
            log_word=cells[11] or "",
            reads=int(cells[12] or ""),
            read_at=_moment(cells[13], what),
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _get_stage(
    connection: Connection, scope: Scope, assignment_id: str, stage: StageName
) -> Stage | None:
    row = connection.execute(
        _SQL_GET_STAGE, (scope.user_id, scope.workspace_id, assignment_id, stage)
    ).fetchone()
    if row is None:
        return None
    what = f"the stored {stage} stage of assignment {assignment_id}"
    try:
        cells = _cells(tuple(row))
        return Stage(
            assignment_id=assignment_id,
            stage=cells[0],  # type: ignore[arg-type]  # validated by the model
            task_id=cells[1],  # type: ignore[arg-type]
            plan=cells[2],
            plan_sha256=cells[3] or "",
            checked_at=_optional_moment(cells[4], what),
            created_at=_moment(cells[5], what),
            checked_run=int(cells[6] or "0"),
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _get_repo(connection: Connection, scope: Scope, name: str) -> ForgeRepo | None:
    row = connection.execute(_SQL_GET_REPO, (scope.user_id, scope.workspace_id, name)).fetchone()
    return None if row is None else _repo(scope, row)


def _shown(cell: object) -> str:
    """One cell as text for a comparison or a name in a message, whatever
    it holds: bytes that are not UTF-8 become the replacement character.
    Never what a row is built from."""
    if isinstance(cell, bytes):
        return cell.decode("utf-8", errors="replace")
    return "" if cell is None else str(cell)


def _cells(row: tuple[object, ...]) -> tuple[str | None, ...]:
    """A row that was selected as bytes, as text. Raises
    :class:`ValueError` for a cell that is not UTF-8."""
    return tuple(
        cell.decode("utf-8") if isinstance(cell, bytes) else None if cell is None else str(cell)
        for cell in row
    )


def _repo(scope: Scope, row: tuple[object, ...]) -> ForgeRepo:
    what = f"the stored repository {_shown(row[0])}"
    try:
        cells = _cells(row)
        return ForgeRepo(
            name=cells[0],  # type: ignore[arg-type]  # validated by the model
            scope=scope,
            status=cells[1],  # type: ignore[arg-type]
            path=cells[2],  # type: ignore[arg-type]
            config=RepoConfig.model_validate_json(cells[3] or ""),
            revision=cells[4],  # type: ignore[arg-type]
            created_at=_moment(cells[5], what),
            updated_at=_moment(cells[6], what),
        )
    except ValueError as exc:
        # A ValidationError and a UnicodeDecodeError are both one.
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _stored_repo(scope: Scope, row: tuple[object, ...]) -> ForgeRepo | InvalidRow:
    try:
        return _repo(scope, row)
    except StorageError:
        return InvalidRow(id=_shown(row[0]), status=_shown(row[1]))


def _get_assignment(connection: Connection, scope: Scope, assignment_id: str) -> Assignment | None:
    row = connection.execute(
        _SQL_GET_ASSIGNMENT, (scope.user_id, scope.workspace_id, assignment_id)
    ).fetchone()
    return None if row is None else _assignment(scope, row)


def _existing(connection: Connection, scope: Scope, assignment_id: str) -> Assignment:
    assignment = _get_assignment(connection, scope, assignment_id)
    if assignment is None:
        raise StorageError(f"there is no assignment {assignment_id} for {scope}")
    return assignment


def _assignment(scope: Scope, row: tuple[object, ...]) -> Assignment:
    what = f"the stored assignment {_shown(row[0])}"
    try:
        cells = _cells(row)
        return Assignment(
            id=cells[0],  # type: ignore[arg-type]  # validated by the model
            scope=scope,
            repo=cells[1],  # type: ignore[arg-type]
            title=cells[2],  # type: ignore[arg-type]
            requirement=cells[3],  # type: ignore[arg-type]
            requirement_sha256=cells[4],  # type: ignore[arg-type]
            status=cells[5],  # type: ignore[arg-type]
            config=AssignmentConfig.model_validate_json(cells[6] or ""),
            approval=None if not cells[7] else Approval.model_validate_json(cells[7]),
            created_at=_moment(cells[8], what),
            created_by=cells[9] or "",
            approved_at=_optional_moment(cells[10], what),
            approved_by=cells[11] or "",
            cancelled_at=_optional_moment(cells[12], what),
            cancelled_by=cells[13] or "",
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _stored_assignment(scope: Scope, row: tuple[object, ...]) -> Assignment | InvalidRow:
    try:
        return _assignment(scope, row)
    except StorageError:
        return InvalidRow(id=_shown(row[0]), status=_shown(row[5]))


def _change(assignment_id: str, row: Sequence[object]) -> Change:
    what = f"row {_shown(row[0])} of the change set of {assignment_id}"
    try:
        cells = _cells(tuple(row))
        return Change(
            assignment_id=assignment_id,
            seq=int(cells[0] or ""),
            path=cells[1],  # type: ignore[arg-type]  # validated by the model
            before_sha256=cells[2],  # type: ignore[arg-type]
            after_sha256=cells[3],  # type: ignore[arg-type]
            after_bytes=int(cells[4] or ""),
            original=cells[5],
            task_id=cells[6] or "",
            execution_id=cells[7] or "",
            created_at=_moment(cells[8], what),
        )
    except ValueError as exc:
        raise StorageError(f"{what} is not valid and can't be used") from exc


def _stored_change(assignment_id: str, row: Sequence[object]) -> Change | InvalidRow:
    try:
        return _change(assignment_id, row)
    except StorageError:
        return InvalidRow(id=_shown(row[0]), status="change")
