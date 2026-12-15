"""What the worker does for a task that belongs to an engineering
assignment (ADR-0022, slices 3 and 4, sections 17 and 18): the one place a
run is given the file tools, and the one place a reviewer's run is given
what it is shown.

**Switched off unless the founder switches it on.** Whether a model gets
file tools at all is decision 7 of ADR-0022, and it is the founder's.
Everything here does nothing while ``VANTHOR_FORGE_RUNS`` is not set
(:attr:`vanthor.config.settings.Settings.forge_runs`, off by default): a
stage's task is then not run at all, and says why.

The worker calls two functions and knows nothing else of Forge:

* :func:`prepare`, for a task it has claimed and before the run is built.
  A task no assignment queued is none of this module's business (``None``):
  that is found out with a store that only reads, and nothing that writes
  is opened for it. A task that *is* a stage's task is run as one or not at all: every
  reason not to is a :class:`NotRun`, which fails the task without a model
  call, with a ``forge.refused`` record. Otherwise the file tools of that
  one assignment are put into that one run's registry: the three that read
  for the planner, and the one that writes too for the coder.
* :func:`settle_stages`, after a task ended: the store moves an assignment whose
  stage's task is over, from the stored rows.

**The review (slice 4).** A reviewer's task is queued by the store, in the
write that completes the coder's. :func:`prepare` runs it as a check of
ADR-0021, section 17, and loosens none of that section's rules: no tool at
all, the verifier's objective in the harness's words, and a verdict line
bound to a token only this run is handed. What it is shown is built here
and by nothing else: the requirement a person approved, and the diff of
the change set, each file's diff whole or not at all
(:func:`vanthor.forge.changeset.review_diff`). No model chooses a
character of it. A reviewing run that is refused fails no assignment: its
review ends without a verdict (ADR-0021, decision 36).

**The cost limit (slice 4, settles decision 61).** For an assignment with
a limit, every stage's run is admitted by the usage ledger bound to that
assignment (:func:`_ledger`): reserve, then settle, under the ledger's own
lock, like every budget. A run that has no room is not started, and its
assignment fails with ``cost_limit``.

What a stage's run is held to, here and not by trust:

* **Only the task a person's approval queued.** The store leads from the
  claimed task to its assignment and stage, and from nothing else: no
  objective, no agent name and no argument makes a task a coder's.
* **Only while the assignment is in that stage**, with the registration it
  was approved with still in place.
* **Only with a model on this machine, unless the repository is the
  sandbox.** The founder decided decision 5 on 2026-12-01: "yes, sandbox
  repo only". A stage's run on any other repository is started only with
  the mock provider, or Ollama at a loopback address. A hosted provider
  may be sent what a run reads only for the one repository a person
  marked as the sandbox, for an assignment approved while it was marked,
  and only while the mark is still there (:func:`provider_refusal`, asked
  again before every run).
* **Before each run, of either stage, the checkout is read again** (the
  way slice 1 reads it: plain files, read-only), and a checkout that is
  not at the approved commit starts no run and fails the assignment:
  ``checkout_moved``. The store keeps which run was checked.
* **The tools are this run's.** They are handed the claimed task's ID and
  its lease token, which no model sees. The store refuses a write unless
  the task is the stage's, the token is the queue's current one, and the
  look at the checkout was made for this run; the tools that read ask the
  store before each call.
* **A refusal is final.** The assignment fails with it, and the worker
  ends the task whatever attempts it has: none of these reasons goes away
  by trying again.
* **No plugin's tool may bear a file tool's name** (decision 47): beside
  one, no stage's run is started.
* **A stage's run gets the file tools and no other tool.** Not
  ``delegate``, not a plugin's: what a planner or a coder can do is read
  and write files of one checkout.

Building the tools still authorizes nothing by itself. A call needs the
tool among the agent's stored tools, the name in
``VANTHOR_ALLOWED_TOOLS``, a rule of the workspace's policy that a person
*stored* (the four tools are in no default policy, so the allowlist alone
allows none of them: ``cli/security.load_policy``), and for
``repo_write`` an approval a person stored with the agent beforehand: the
worker asks nobody.

**ADR-0030 disables the Claude Code coder before launch.** The following
describes the ADR-0026 bridge retained for synthetic tests. A coder named
``claude_code`` would run one process of the Claude Code CLI
(:mod:`vanthor.forge.coder_process`), and this module is the only one
that calls it. :func:`prepare` checks everything it checks for any coder
(the switch, the sandbox mark through the unchanged
:func:`provider_refusal`, the registration, the commit) and then returns
a :class:`StageRun` with ``coder`` set and no tool. :func:`run_coder`
then makes a copy of the checkout, lets the store count the run against
the day's limit, starts the process in the copy, and, **only after a
clean end**, brings each file the process changed into the change set
with the store's ``record_write``, the call ``repo_write`` makes, after
every one of them passed the rules a ``repo_write`` passes. One refused
file and nothing is written. For this one stage the check is after the
third-party agent acted on a copy and before anything is kept, not
before each write: SECURITY.md says what that costs.

This module and ``cli/forge.py`` are the only ones that open the forge
store or import the ``forge`` package, and only this one calls
:func:`vanthor.forge.tools.file_tools` or anything of
``forge/coder_process.py``.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from vanthor.cli import budget as budget_cli
from vanthor.cli import security
from vanthor.config.settings import Settings, env_name
from vanthor.context.builder import change_frame_chars
from vanthor.core.errors import (
    AssignmentBudgetExceeded,
    BudgetExceeded,
    StorageError,
)
from vanthor.forge import coder_process, files
from vanthor.forge.changeset import assemble, review_diff
from vanthor.forge.checkout import CheckoutError, checkout_root, read_checked_out
from vanthor.forge.tools import file_tools
from vanthor.gateway.accounting import PriceTable
from vanthor.memory.agents import (
    CANCELLED_CODE,
    MAX_ERROR_CHARS,
    MAX_RESULT_CHARS,
    STOPPED_CODE,
    AgentRecord,
    Claim,
    TaskOutcome,
)
from vanthor.memory.delegated import DelegatedResult
from vanthor.memory.forge import (
    ABSENT,
    CODER_PROCESS_PROVIDER,
    FILE_TOOLS,
    MAX_CODER_PROCESS_RUNS_PER_DAY,
    MAX_REVIEW_DIFF_CHARS,
    MAX_WRITES,
    REVIEW_CONTEXT_LINES,
    SANDBOX_CLEARED,
    STAGE_ROLE,
    TOOL_REFUSALS,
    WRITE_TOOL,
    Approval,
    Assignment,
    FileRefused,
    ForgeRepo,
    InvalidRow,
    PendingWrite,
    RefusalReason,
    ToolRefusal,
    hosted_allowed,
    sandbox_withdrawn,
    write_refusal,
)
from vanthor.memory.proposals import shown_as_stored
from vanthor.memory.sqlite_forge import (
    ForgeRefused,
    SQLiteForgeStore,
    has_forge_tables,
)
from vanthor.memory.store import Scope
from vanthor.memory.usage import (
    AssignmentAllowance,
    AssignmentSpending,
    RunUsage,
    SpendingLedger,
    UsageLine,
)
from vanthor.runtime.execution import new_id
from vanthor.tools.registry import ToolRegistry

# The names a stage's run may be given, and that no other run has.
TOOL_NAMES: frozenset[str] = frozenset(FILE_TOOLS)
# The variable that switches Forge's runs on. Said in every refusal.
SWITCH = env_name("forge_runs")
RUNS_OFF = (
    f"Forge's runs are switched off: {SWITCH} is not set where this runs. Whether a model "
    "gets file tools at all is the founder's decision (ADR-0022, decision 7)"
)


# Where a model may be for a repository that is not the sandbox: on this
# machine.
LOCAL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
# The founder's answer to decision 5 of ADR-0022, as every refusal says it.
SANDBOX_ONLY = (
    "what a file tool reads is sent to the agent's model provider, and the founder's "
    "decision (ADR-0022, decision 5, 2026-12-01) is that only the sandbox repository's "
    "text may be sent to a provider that is not on this machine"
)
LOCAL_ONLY = "runs only with the mock provider or with Ollama on this machine"


# The error code of a stage's run that the ledger refused for its
# assignment's cost limit. A task that ends with it is not tried again:
# no day ends for an assignment's limit.
COST_LIMIT_CODE = AssignmentBudgetExceeded.code


# The Claude Code coder (ADR-0026). The variable that names the CLI, said
# in every refusal, and the error codes of a coder's run that the CLI made.
CLI_PATH = env_name("claude_code_path")
CODER_ONLY_CODE = "forge_coder_process_only"
CODER_FAILED_CODE = "forge_coder_process_failed"
CODER_REFUSED_CODE = "forge_coder_process_refused"
# What the CLI is asked before the stage's own objective. The objective was
# written for a coder with VANTHOR's four file tools and is shown unchanged,
# with its requirement and plan between their token lines as data: this
# text only says which tools stand in for the ones it names.
CODER_PREAMBLE = (
    "You are run by VANTHOR Forge as the coder of one engineering assignment. Your "
    "current directory is a copy of the repository. Work only inside it.\n"
    "The text below names tools called repo_list, repo_read, repo_search and repo_write. "
    "You do not have those. Use Glob and Grep where it says repo_list and repo_search, "
    "Read where it says repo_read, and Edit and Write where it says repo_write. No sha256 "
    "is asked of you.\n"
    "You can't run anything, and you can't delete, rename or move a file: a file you "
    "remove is not removed. Only files under the writable patterns named below are kept, "
    "and one file outside them means none of your changes is kept. Write text files in "
    "UTF-8 with line feeds only.\n"
    "When you are done, answer with a short summary of what you changed.\n"
)


def runs_coder_process(agent: AgentRecord) -> bool:
    """Whether ``agent`` names the Claude Code CLI instead of a model."""
    return agent.config.provider == CODER_PROCESS_PROVIDER


@dataclass(frozen=True)
class CoderProcess:
    """What :func:`prepare` checked for a coder's stage that the Claude
    Code CLI runs: the program a person configured, as the one real file
    it was resolved to then (the process is started by that path, and not
    if the file has changed since), and the model the agent names."""

    program: coder_process.Program
    model: str


def coder_directory(database: Path) -> Path:
    """Where the working directories of the Claude Code coder are made:
    a directory **beside** VANTHOR's data directory, named after it
    (ADR-0026, "Review fixes", L2). Not in the machine's temporary
    directory, where another account can put an ``AGENTS.md`` above it,
    and not inside the data directory or a checkout. Nothing is created
    here."""
    data = database.parent
    return data.parent / f"{data.name or 'vanthor'}-coder"


class NotRun(Exception):
    """A claimed task of an assignment that must not be run. ``code`` is
    the task's error code: ``forge_`` and the reason the audit record
    holds. ``checking``: the task was a review's (it sets off no trigger,
    like every check)."""

    def __init__(
        self,
        reason: RefusalReason,
        message: str,
        *,
        checking: bool = False,
        hand_back: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = f"forge_{reason}"
        self.checking = checking
        # True when the cause passes by itself: the task is handed back to
        # the queue and tried again later, and nothing fails.
        self.hand_back = hand_back


@dataclass(frozen=True)
class StageRun:
    """What :func:`prepare` set up for one run."""

    assignment: str
    stage: str
    # The tools it registered: all this run may be shown.
    tools: frozenset[str]
    # True for a reviewer's run: it is a check (ADR-0021, section 17), so
    # the worker runs it with no tool, no approval and nobody to delegate
    # to, whatever its agent has, and shows it ``shown`` and nothing else.
    checking: bool = False
    # What a reviewing run is shown: the requirement and the diff, as one
    # piece of work to check. Built here, cleaned of secrets, never cut.
    shown: tuple[DelegatedResult, ...] = ()
    # The ledger this run reserves and settles with, where the assignment
    # has a cost limit: the worker's own, bound to the assignment too.
    # None: the run uses the ledger it would have used anyway.
    spending: SpendingLedger | None = None
    # The error codes after which this task is not tried again.
    final_codes: frozenset[str] = frozenset({COST_LIMIT_CODE})
    # Set for a coder's stage that the Claude Code CLI runs (ADR-0026):
    # the worker then calls :func:`run_coder` in place of a model's run.
    coder: CoderProcess | None = None


def provider_refusal(
    settings: Settings, agent: AgentRecord, repo: ForgeRepo, approval: Approval | None
) -> str:
    """Why a run of ``agent`` for an assignment on ``repo`` may not be
    started because of where its model is, or ``""``.

    Whatever a file tool reads is sent to the model provider of the agent
    that reads it, and a reviewer is sent the diff. Decision 5 of ADR-0022
    asked whether repository text may be sent to a hosted provider at all.
    **The founder decided it on 2026-12-01: "yes, sandbox repo only".**
    That is narrower than the ADR recommended (the sandbox and VANTHOR's
    own repository), and this function is where it holds:

    * A model that sends nothing off the machine is allowed for every
      repository, as before the decision (decision 64): the mock
      provider, or Ollama at a loopback address.
    * Any other provider is allowed only where
      :func:`vanthor.memory.forge.hosted_allowed` says so: ``repo`` is
      marked as the sandbox **now**, and ``approval`` (the assignment's,
      or None at the requirement's gate, where there is none yet) was
      given while it was marked. The worker asks before every run, so a
      mark a person clears stops the next run of an assignment that is
      under way.
    * The router is judged as a whole, as before: its routes can name any
      provider, and reading them a second time here could disagree with
      how the router reads them. So it counts as a provider that is not
      on this machine: allowed for the sandbox (where every provider a
      route can name is allowed), refused for every other repository
      (decision 97).

    There is still no setting for any of this: the mark is a stored fact a
    person's command wrote, with an audit record, and not a variable.

    Worked out as the worker works it out: the agent's own provider if it
    names one, otherwise the worker's.
    """
    provider = agent.config.provider or settings.provider
    if provider == "mock":
        return ""
    if provider == "ollama":
        try:
            host = urlsplit(settings.ollama_base_url).hostname or ""
        except ValueError:
            host = ""
        if host.lower() in LOCAL_HOSTS:
            return ""
        uses = "Ollama at a host that is not this machine"
    else:
        uses = f"the provider {provider}"
    if hosted_allowed(repo, approval):
        return ""
    if repo.status == "registered" and repo.config.sandbox:
        # Marked now, and the approval does not have it (or is of another
        # registration of the name): marked after the approval.
        why = (
            f"repository {repo.name} is marked as the sandbox now, and was not when this "
            f"assignment was approved, so the assignment {LOCAL_ONLY}. Cancel it and create "
            "it again to use a hosted provider"
        )
    else:
        why = (
            f"repository {repo.name} is not marked as the sandbox, so an assignment on it "
            f"{LOCAL_ONLY}. For a throwaway repository, `vanthor forge repo sandbox "
            f"{repo.name}` marks it"
        )
    return f"agent {agent.id} would use {uses}: {SANDBOX_ONLY}; {why}"


def _ledger(
    settings: Settings,
    claim: Claim,
    assignment: Assignment,
    spending: SpendingLedger | None,
) -> SpendingLedger | None:
    """The ledger a stage's run of ``assignment`` reserves with, or None
    when the assignment has no cost limit (the run then uses what it would
    have used anyway).

    The worker's own ledger, bound to the assignment as well: whatever it
    already checks (the workspace's budgets, the agent's) it goes on
    checking, and the assignment's limit is one more check under the same
    lock. Where the worker has no ledger (no budget anywhere, and usage is
    not recorded), one is opened for this run: a limit a person stored is
    enforced whether or not anything else is. Raises :class:`StorageError`
    when no ledger can be had: the run is then not started."""
    limit = assignment.config.cost_limit
    if limit is None:
        return None
    allowance = AssignmentAllowance(assignment_id=assignment.id, limit=limit)
    if isinstance(spending, AssignmentSpending):
        return spending.for_assignment(allowance)
    if spending is not None:
        raise StorageError(
            "the usage ledger of this run can't hold a run to an assignment's cost limit"
        )
    # Bound to the assignment only. Binding a ledger to an agent is the
    # worker's (tests/security/test_operate_gate.py), and a worker that has
    # no ledger has no agent's budget to hold this run to.
    return budget_cli.open_store(settings.database_path()).for_assignment(allowance)


def prepare(
    settings: Settings,
    scope: Scope,
    claim: Claim,
    registry: ToolRegistry,
    *,
    spending: SpendingLedger | None = None,
    unpriced: Callable[[], Sequence[str]] = lambda: (),
    clean: Callable[[str], str] = lambda text: text,
) -> StageRun | None:
    """Set up the run of ``claim`` if its task is a stage's task: check
    everything above and put the assignment's file tools into ``registry``
    (a planner's or a coder's run), or build what a reviewer's run is
    shown. None for every other task, and nothing was touched. Raises
    :class:`NotRun`.

    ``spending`` is the ledger the worker would hand the run, ``unpriced``
    answers which models that may answer the run have no price, and
    ``clean`` is the workspace's redaction: what a reviewer is shown is
    cleaned with it before it is measured."""
    path, task = settings.database_path(), claim.task
    # First only a look, with a store that can't write and no key: most
    # tasks are no stage's, and nothing of Forge is opened for writing for
    # them (review L7 of slice 3).
    #
    # **A look that fails does not make the task an ordinary one** (review
    # L4 of slice 4). Slice 3 ran such a task as ordinary, which for a
    # reviewer meant: with its agent's own tools, as no check, and with no
    # reservation against its assignment. Whether a task is a stage's is
    # not known then, so it is not run: it is handed back to the queue and
    # looked at again later. That costs an ordinary task a wait while the
    # database it was just claimed from can't be read, and fails nothing.
    try:
        if not has_forge_tables(path):
            return None
        store = SQLiteForgeStore(path, read_only=True)
        found = store.stage_of_task(scope, task.id)
    except StorageError as exc:
        raise NotRun(
            "unconfirmed",
            f"whether task {task.id} is a stage of an engineering assignment could not be "
            f"read ({exc.message}): it was not run, and is looked at again later",
            hand_back=True,
        ) from exc
    if found is None:
        return None
    # From here on the task is a stage's task, and is run as one or not at
    # all.
    assignment_id, stage = found
    reviewing = stage == "reviewing"
    try:
        store = SQLiteForgeStore(path, digest_key=security.open_argument_key(path))
    except StorageError as exc:
        raise NotRun("invalid", exc.message, checking=reviewing) from exc

    def refused(reason: RefusalReason, message: str) -> NotRun:
        # Recorded, and the assignment fails with it, in one write: a
        # stage whose task was refused would be refused again. The refusal
        # reaches the task whatever becomes of that write. (A refused
        # review fails no assignment: the store ends it without a verdict.
        # Only the cost limit fails one in its review too.)
        with contextlib.suppress(StorageError):
            store.refuse_run(scope, assignment_id, reason, task_id=task.id)
        return NotRun(reason, message, checking=reviewing)

    what = f"assignment {assignment_id}"
    if not settings.forge_runs:
        raise refused("runs_off", f"{RUNS_OFF}: the {stage} task of {what} was not run")
    try:
        assignment = store.get_assignment(scope, assignment_id)
        repo = None if assignment is None else store.get_repo(scope, assignment.repo)
    except StorageError as exc:
        raise refused("invalid", exc.message) from exc
    approval = None if assignment is None else assignment.approval
    if (
        assignment is None
        or approval is None
        or assignment.status != stage
        or claim.agent.id != getattr(assignment.config.roles, STAGE_ROLE[stage])
    ):
        now = "gone" if assignment is None else assignment.status
        raise refused(
            "stage_closed",
            f"{what} is {now}, not {stage}: its {stage} task is not run (any more)",
        )
    # ADR-0027. The stage is run by the agent a person was shown, at the
    # revision Forge stored in the write that queued this task, or not at
    # all. Compared with the agent of the claim, which is the agent this
    # run is built from: an edit after the claim changes neither. A stage
    # from before the revision was stored (``""``) names no agent anybody
    # approved, and is not run either. The assignment fails with the
    # refusal (a review ends without a verdict), so nothing waits in the
    # queue for an approval that can't be given in place.
    try:
        bound = store.stage_revision(scope, task.id)
    except StorageError as exc:
        raise refused("invalid", exc.message) from exc
    if not bound or bound != claim.agent.revision:
        why = (
            f"agent {claim.agent.id} was changed after the {stage} task of {what} was queued"
            if bound
            else f"the {stage} task of {what} was queued before agent revisions were stored"
        )
        raise refused(
            "agents_changed",
            f"{why}, and a person approved another state of it: the task was not run. "
            "Create and approve a new assignment",
        )
    if repo is None or repo.status != "registered":
        raise refused(
            "repo_removed",
            f"repository {assignment.repo} is not registered (any more): nothing of {what} runs",
        )
    if repo.revision != approval.repo_revision or repo.path != approval.checkout:
        raise refused(
            "registration_changed",
            f"the registration of repository {repo.name} is not the one {what} was approved "
            "with: nothing of it runs. Cancel it and create it again",
        )
    if sandbox_withdrawn(repo, approval):
        # Decision 98. A person cleared the mark of the sandbox since this
        # assignment was approved for it: that stops the assignment, with
        # any provider. (The store refuses every call of a run that is
        # going on for the same reason.)
        raise refused(
            "sandbox_cleared",
            f"{what} {SANDBOX_CLEARED} (`vanthor forge repo sandbox {repo.name}`): its "
            f"{stage} task was not run",
        )
    elsewhere = provider_refusal(settings, claim.agent, repo, approval)
    if elsewhere:
        # Decision 5: a hosted provider for the sandbox repository only.
        # Asked here before every run, of every stage, with the row as it
        # is now: a planner's run reads the repository too, a reviewer's
        # is sent the diff, and a mark a person cleared since the approval
        # stops the next run.
        raise refused("provider_not_local", f"{elsewhere}: the {stage} task of {what} was not run")
    # The cost limit (section 18). First a look, which costs nothing: an
    # assignment that has nothing left starts no run. Then the ledger that
    # decides, under its own lock, when the run reserves.
    ledger: SpendingLedger | None = None
    if assignment.config.cost_limit is not None:
        try:
            spent = store.cost_limit_reached(scope, assignment_id)
            ledger = _ledger(settings, claim, assignment, spending)
        except StorageError as exc:
            raise refused(
                "failed",
                f"{what} has a cost limit, and the usage ledger that would enforce it is "
                f"not available ({exc.message}): its {stage} task was not run",
            ) from exc
        if spent:
            raise refused(
                "cost_limit",
                f"the cost limit of {assignment.config.cost_limit} of {what} is reached by "
                f"what its runs have cost: its {stage} task was not run, and the assignment "
                "has failed",
            )
        missing = sorted(unpriced())
        if missing:
            raise refused(
                "no_price",
                f"{what} has a cost limit, and there is no price for {', '.join(missing)} in "
                "VANTHOR_PRICE_TABLE: a run whose cost can't be computed is not started. Add "
                "a price (0 for a model that costs nothing)",
            )
    # Refuse the bridge before resolving the path or preparing the copy.
    # A configured program and an approved sandbox do not demonstrate
    # OS confinement (ADR-0030).
    cli: CoderProcess | None = None
    if runs_coder_process(claim.agent):
        if stage != "working":
            raise refused(
                "coder_process_only",
                f"agent {claim.agent.id} names the Claude Code CLI (provider "
                f"{CODER_PROCESS_PROVIDER}), which is the coder of an assignment and nothing "
                f"else: the {stage} task of {what} was not run",
            )
        confinement = coder_process.confinement_problem()
        if confinement is not None:
            raise refused("coder_process_off", confinement)
        program = settings.claude_code_path or ""
        problem = coder_process.program_problem(
            program, apart_from=(Path(approval.checkout), path.parent)
        )
        problem = (
            f"{CLI_PATH} {problem}"
            if problem is not None
            else coder_process.model_problem(claim.agent.config.model)
        )
        # Resolved once, here: the path that was checked is the path that
        # is started (ADR-0026, "Review fixes", L4).
        resolved = None if problem is not None else coder_process.resolve_program(program)
        if problem is None and resolved is None:
            problem = f"{CLI_PATH} does not exist"
        if problem is not None or resolved is None:
            raise refused(
                "coder_process_off",
                f"the Claude Code coder of {what} was not started: {problem}. It is off "
                f"unless {CLI_PATH} holds the absolute path of the Claude Code CLI on this "
                "machine (ADR-0026, section 8)",
            )
        cli = CoderProcess(program=resolved, model=claim.agent.config.model or "")
    if reviewing:
        return _prepare_review(store, scope, claim, assignment, ledger, clean, refused)
    taken = sorted(TOOL_NAMES & set(registry.names()))
    if taken:
        # Decision 47. Beside a plugin's tool of that name a model could
        # not tell which one it calls, and neither could a person reading
        # the log. The assignment's run is what gives way.
        raise refused(
            "tool_name_taken",
            f"a plugin of {scope} has a tool named {', '.join(taken)}, which is the name of a "
            f"file tool: nothing of {what} runs beside it. Disable that plugin",
        )
    # Read again, now, before anything of the checkout is read or written
    # (section 16.11, L3, and for a planner's run too: its plan is about
    # the commit a person approved). Read-only, from plain files: VANTHOR
    # never runs git.
    root = Path(approval.checkout)
    try:
        commit = read_checked_out(root).commit if checkout_root(root) == root else ""
    except CheckoutError:
        commit = ""
    try:
        store.check_base(scope, assignment_id, task_id=task.id, commit=commit)
        # A reclaimed task can inherit writes from a previous attempt.
        # HEAD alone cannot show drift in those files. Check them before
        # either coder sees the checkout, even if it will edit other paths.
        if stage == "working":
            if not store.reconcile(
                scope,
                assignment_id,
                checkout=approval.checkout,
                read=partial(files.read_file, root),
            ):
                raise refused(
                    "invalid",
                    f"partial or uncertain write batch. Inspect the checkout and run "
                    f"forge changes {assignment_id} --reconcile",
                )
            view = assemble(store.list_changes(scope, assignment_id), approval)
            if view.problems:
                raise refused(
                    "invalid",
                    "the previous change set is incomplete or differs from the checkout. "
                    "Inspect the checkout and forge changes before continuing",
                )
    except ForgeRefused as exc:
        # The store recorded it, and failed the assignment with it.
        raise NotRun(exc.reason, exc.message) from exc
    except StorageError as exc:
        raise refused("failed", exc.message) from exc
    if cli is not None:
        # No tool of VANTHOR's is built for this run: the CLI has its own,
        # and what it changes in its copy is checked by :func:`run_coder`.
        return StageRun(
            assignment=assignment_id,
            stage=stage,
            tools=frozenset(),
            spending=ledger,
            coder=cli,
        )
    try:
        tools = file_tools(
            store,
            assignment,
            data_directory=path.parent.resolve(),
            task_id=task.id,
            # The queue's fencing token for this one run: the store
            # answers a tool only while this run holds the task.
            lease_token=claim.lease_token,
            write=stage == "working",
        )
    except (ValueError, OSError) as exc:
        raise refused("invalid", f"the file tools of {what} could not be built: {exc}") from exc
    for tool in tools:
        registry.register(tool)
    return StageRun(
        assignment=assignment_id,
        stage=stage,
        tools=frozenset(tool.name for tool in tools),
        spending=ledger,
    )


def _coder_failed(
    code: str, message: str, *, execution_id: str = "", final: bool = True
) -> TaskOutcome:
    return TaskOutcome(
        state="cancelled" if code in {STOPPED_CODE, CANCELLED_CODE} else "failed",
        execution_id=execution_id,
        final=final,
        error_code=code[:64],
        error_message=message[:MAX_ERROR_CHARS],
    )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class _Write:
    """One file of the copy that passed every rule: what the checkout's
    file holds now (None: there is none), and what it is to hold."""

    path: str
    current: bytes | None
    before_text: str | None
    data: bytes


def _admit(
    store: SQLiteForgeStore,
    scope: Scope,
    assignment: Assignment,
    approval: Approval,
    copy: coder_process.Copy,
    found: coder_process.Found,
) -> tuple[list[_Write], list[ToolRefusal]]:
    """Ask about every file the CLI changed in its copy, before any is
    written (ADR-0026, section 6.6): the path rules a ``repo_write``
    passes, that the checkout's file is still what was copied, that the
    text is text a person can read in a diff, and the bounds of the
    change set with these files in it. Returns what may be written, and
    one word per refusal. With one refusal the caller writes nothing."""
    root = Path(approval.checkout)
    refusals: list[ToolRefusal] = [
        word if word in TOOL_REFUSALS else "invalid"  # type: ignore[misc]
        for _path, word in found.refused
    ]
    writes: list[_Write] = []
    bounds = approval.narrowed()
    for candidate in found.candidates:
        path, data = candidate.path, candidate.data
        refused = write_refusal(approval, path)
        if refused is not None:
            refusals.append(refused[0])
            continue
        try:
            current = files.read_file(root, path)
        except FileRefused as exc:
            refusals.append(exc.reason or "invalid")
            continue
        copied = copy.manifest.get(path)
        if (copied is None) != (current is None) or (
            current is not None and _sha256(current) != copied
        ):
            # A file of the checkout that the CLI was not shown, or one
            # that changed while it ran: not what its edit started from.
            refusals.append("hash_mismatch")
            continue
        try:
            before = None if current is None else current.decode("utf-8")
            after = data.decode("utf-8")
        except UnicodeDecodeError:
            refusals.append("not_text")
            continue
        if not shown_as_stored(after):
            refusals.append("not_text")
            continue
        if len(data) > bounds.max_file_bytes:
            refusals.append("bound")
            continue
        writes.append(_Write(path=path, current=current, before_text=before, data=data))
    # The bounds of the whole change set, with what earlier runs wrote (a
    # fix round adds to the rows of the first run). The store works them
    # out again under its lock for every write.
    latest: dict[str, tuple[str, int]] = {}
    rows = store.list_changes(scope, assignment.id)
    for row in rows:
        if isinstance(row, InvalidRow):
            refusals.append("invalid")
            break
        latest[row.path] = (row.after_sha256, row.after_bytes)
    for write in writes:
        last = latest.get(write.path)
        if last is not None and (write.current is None or last[0] != _sha256(write.current)):
            refusals.append("hash_mismatch")
        latest[write.path] = (_sha256(write.data), len(write.data))
    if (
        len(latest) > bounds.max_files
        or sum(size for _hash, size in latest.values()) > bounds.max_total_bytes
        or len(rows) + len(writes) > MAX_WRITES
    ):
        refusals.append("bound")
    return writes, refusals


def run_coder(
    settings: Settings,
    scope: Scope,
    claim: Claim,
    stage: StageRun,
    *,
    spending: SpendingLedger | None,
    prices: PriceTable,
    clean: Callable[[str], str],
    stop_reason: Callable[[], str | None],
    cancelled: Callable[[], bool],
    say: Callable[[str], None],
) -> TaskOutcome:
    """Run the coder's stage :func:`prepare` set up for the Claude Code
    CLI, and report it as a task's outcome (ADR-0026, section 6).

    In this order, and each step only if the one before held: a copy of
    the checkout is made; the usage ledger admits the run (where there is
    one, with a price of exactly 0 that a person wrote into the price
    table); the store counts the run against the day's limit and records
    that it starts; the process runs in the copy; the real checkout is
    looked at again, and **if anything changed there while the CLI ran,
    nothing is taken** (``outside_write``); **after a clean end only**,
    every changed file is asked about, and if all pass each is
    written with ``record_write``. A timeout, a stop, a crash, an
    unexpected init event or one refused file takes nothing. The copy is
    removed whatever happened, and how the run ended is recorded whatever
    happened.

    ``spending`` is the worker's ledger for this run (the stage's own is
    used where the assignment has a cost limit), ``clean`` the workspace's
    redaction for the stored answer, ``stop_reason`` the stop file's
    question and ``cancelled`` whether this run was told to end (Ctrl-C, a
    lost lease). Never raises for a run that failed."""
    cli, task = stage.coder, claim.task
    path = settings.database_path()
    execution_id = new_id("exe")
    what = f"assignment {stage.assignment}"
    if cli is None:  # pragma: no cover - the worker asks first
        return _coder_failed(CODER_FAILED_CODE, f"{what} has no Claude Code coder")
    try:
        store = SQLiteForgeStore(path, digest_key=security.open_argument_key(path))
        assignment = store.get_assignment(scope, stage.assignment)
    except StorageError as exc:
        return _coder_failed(CODER_FAILED_CODE, exc.message)
    approval = None if assignment is None else assignment.approval
    if assignment is None or approval is None:
        return _coder_failed(CODER_FAILED_CODE, f"{what} is gone, or was never approved")

    def refuse(reason: RefusalReason, message: str) -> TaskOutcome:
        with contextlib.suppress(StorageError):
            store.refuse_run(scope, assignment.id, reason, task_id=task.id)
        return _coder_failed(f"forge_{reason}", message, execution_id=execution_id)

    ledger = spending if stage.spending is None else stage.spending
    if ledger is not None:
        # A subscription has no price per token, so nothing here can hold
        # the run to an amount. The run is recorded with a cost of 0 only
        # where a person wrote that 0 into the price table: "I know this
        # is not metered" is a person's statement, never a default.
        price = prices.price_for(CODER_PROCESS_PROVIDER, cli.model)
        if price is None or not price.is_free:
            return refuse(
                "no_price",
                f"the usage of {what} is recorded, and VANTHOR_PRICE_TABLE has no price of 0 "
                f"for {CODER_PROCESS_PROVIDER}/{cli.model}: the Claude Code coder runs on a "
                "subscription that VANTHOR can't meter, and a person says so with an explicit "
                "0 (input and output). It was not started",
            )
    root = Path(approval.checkout)
    try:
        copy = coder_process.make_copy(
            approval, under=coder_directory(path), apart_from=(path.parent,)
        )
    except coder_process.CopyRefused as exc:
        return refuse("coder_process_off", f"{exc}. Nothing was started for {what}")
    try:
        # The tripwire (ADR-0026, "Review fixes", M1): what the real
        # checkout and its .git hold before the process exists.
        watched = coder_process.watch(root)
    except coder_process.CopyRefused as exc:
        copy.remove()
        return refuse(
            "coder_process_off",
            f"{exc}. The checkout could not be watched for writes, so nothing was started "
            f"for {what}",
        )
    reserved = False
    ended, version, written, refused_count = "not_started", "", 0, 0
    outside = coder_process.Outside()
    result = coder_process.Result(ended="not_started")
    found = coder_process.Found(candidates=(), refused=(), deleted=0)
    counted = False
    try:
        if ledger is not None:
            try:
                ledger.reserve(
                    scope,
                    execution_id=execution_id,
                    currency=prices.currency,
                    max_cost=Decimal(0),
                    timeout_seconds=coder_process.DEADLINE_SECONDS,
                    spends_nothing=True,
                )
                reserved = True
            except BudgetExceeded as exc:
                return TaskOutcome(
                    state="budget_exhausted",
                    execution_id=execution_id,
                    attempted=False,
                    error_code=exc.code,
                    error_message=exc.message[:MAX_ERROR_CHARS],
                )
            except StorageError as exc:
                return _coder_failed(
                    CODER_FAILED_CODE,
                    f"the run was not started because its usage can't be recorded: {exc.message}",
                    execution_id=execution_id,
                )
        try:
            number = store.start_coder_process(
                scope,
                assignment.id,
                task_id=task.id,
                lease_token=claim.lease_token,
                model=cli.model,
                files=len(copy.manifest),
                total_bytes=copy.total_bytes,
            )
            counted = True
        except ForgeRefused as exc:
            # The store recorded it, and failed the assignment with it.
            return _coder_failed(f"forge_{exc.reason}", exc.message, execution_id=execution_id)
        except StorageError as exc:
            return _coder_failed(CODER_FAILED_CODE, exc.message, execution_id=execution_id)
        say(
            f"Starting the Claude Code CLI as the coder of {what} (model {cli.model}, run "
            f"{number} of {MAX_CODER_PROCESS_RUNS_PER_DAY} today, {len(copy.manifest)} file(s) "
            "copied). What it is shown is sent to Anthropic under the account the CLI is "
            "signed in to"
        )
        stopped_by = ""

        def should_stop() -> str | None:
            nonlocal stopped_by
            if stop_reason() is not None:
                stopped_by = STOPPED_CODE
                return "runs are stopped (`vanthor stop`): the Claude Code coder was ended"
            if cancelled():
                stopped_by = CANCELLED_CODE
                return "the run was cancelled: the Claude Code coder was ended"
            try:
                closed = store.why_not_open(
                    scope, assignment.id, task_id=task.id, lease_token=claim.lease_token
                )
            except StorageError:
                closed = ("invalid", "the assignment could not be looked at")
            if closed is not None:
                stopped_by = CODER_FAILED_CODE
                return f"{closed[1]}: the Claude Code coder was ended"
            return None

        result = coder_process.run(
            cli.program.path,
            cli.model,
            CODER_PREAMBLE + task.objective,
            copy,
            os.environ,
            found=cli.program,
            should_stop=should_stop,
        )
        ended, version = result.ended, result.version
        # Before anything else is decided, and before VANTHOR writes a
        # byte itself: did the CLI stay in its copy? However it ended.
        outside = coder_process.changed_outside(copy, root, watched)
        if outside:
            ended = "outside_write"
            say(
                f"While the Claude Code coder of {what} ran, something changed where it must "
                f"not write: {outside.tree} name(s) in the checkout, {outside.git} in its "
                f".git (config, hooks, info, HEAD), {outside.beside} beside its working "
                "directory. Either the CLI's own confinement did not hold, or something "
                "else wrote there (an editor, a command in another window). Nothing the "
                "CLI changed was taken, and VANTHOR put nothing back: look at `git status`, "
                f".git/hooks and .git/config in {approval.checkout} before anything else is "
                "done with it"
            )
            return _coder_failed(
                CODER_FAILED_CODE,
                f"the checkout of {what} changed while the Claude Code coder ran "
                f"(outside_write: {outside.tree} in the working tree, {outside.git} in .git, "
                f"{outside.beside} beside the copy). Nothing was taken and nothing was put "
                "back: look at `git status`, .git/hooks and .git/config there first",
                execution_id=execution_id,
            )
        if result.ended != coder_process.COMPLETED:
            code = stopped_by if result.ended == "stopped" and stopped_by else CODER_FAILED_CODE
            return _coder_failed(
                code,
                f"the Claude Code coder of {what} did not end cleanly ({result.ended}): "
                f"{result.detail}. Nothing it changed was taken",
                execution_id=execution_id,
                # A person stopped it: whether it is tried again is the
                # queue's rule. Everything else would end the same way.
                final=code == CODER_FAILED_CODE,
            )
        found = coder_process.compare(copy)
        try:
            writes, refusals = _admit(store, scope, assignment, approval, copy, found)
        except StorageError as exc:
            ended = "not_recorded"
            return _coder_failed(CODER_FAILED_CODE, exc.message, execution_id=execution_id)
        if refusals:
            ended, refused_count = "refused", len(refusals)
            for reason in refusals:
                with contextlib.suppress(StorageError):
                    store.record_tool_refusal(
                        scope,
                        assignment.id,
                        tool=WRITE_TOOL,
                        reason=reason,
                        task_id=task.id,
                        execution_id=execution_id,
                    )
            words = ", ".join(sorted(set(refusals)))
            return _coder_failed(
                CODER_REFUSED_CODE,
                f"the Claude Code coder of {what} changed {len(refusals)} file(s) or name(s) "
                f"that no assignment may change here ({words}): none of its "
                f"{len(found.candidates)} change(s) was written. `vanthor audit list` has one "
                "forge.refused record for each",
                execution_id=execution_id,
            )
        batch = []
        for write in writes:
            pending = PendingWrite(
                checkout=approval.checkout,
                path=write.path,
                before_sha256=ABSENT if write.current is None else _sha256(write.current),
                before_text=write.before_text,
                after_sha256=_sha256(write.data),
                after_bytes=len(write.data),
                task_id=task.id,
                execution_id=execution_id,
                lease_token=claim.lease_token,
            )
            batch.append(
                (
                    pending,
                    partial(files.write_file, root, write.path, write.data, expected=write.current),
                )
            )
        if batch:
            first, publish = batch[0]
            try:
                answer = store.record_write(
                    scope,
                    assignment.id,
                    first,
                    apply=publish,
                    remaining=batch[1:],
                    read=partial(files.read_file, root),
                )
            except StorageError as exc:
                ended = "not_recorded"
                return _coder_failed(CODER_FAILED_CODE, exc.message, execution_id=execution_id)
            if not answer.accepted:
                ended, refused_count = "refused", 1
                return _coder_failed(
                    CODER_REFUSED_CODE,
                    f"the Claude Code coder of {what}: batch was refused ({answer.message})",
                    execution_id=execution_id,
                )
            written = len(batch)
        if found.deleted:
            say(
                f"The Claude Code coder of {what} removed {found.deleted} file(s) in its "
                "copy: Forge has no delete, so they are as they were"
            )
        answer_text = clean(result.answer)[:MAX_RESULT_CHARS].strip()
        return TaskOutcome(
            state="completed",
            execution_id=execution_id,
            result=answer_text or f"The Claude Code coder changed {written} file(s).",
            iterations=result.turns,
            model_calls=result.turns,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            currency=prices.currency,
            cost=Decimal(0),
        )
    finally:
        # Three things, each whatever the others did: the record of how the
        # run ended is not lost because the directory could not be removed
        # or the ledger refused a number (ADR-0026, "Review fixes", L5).
        try:
            copy.remove()
        except Exception as exc:  # said, and the record below is still written
            say(f"The working directory of {what} could not be removed ({type(exc).__name__})")
        if reserved and ledger is not None:
            # Tokens as the CLI's result event reported them, at the price
            # of 0 a person wrote. The dollar figure the CLI prints is what
            # the tokens would cost at API prices, not a bill: not stored.
            try:
                ledger.settle(
                    scope,
                    execution_id,
                    RunUsage(
                        state="completed" if ended == coder_process.COMPLETED else "failed",
                        currency=prices.currency,
                        cost=Decimal(0),
                        known_cost=Decimal(0),
                        lines=(
                            UsageLine(
                                provider=CODER_PROCESS_PROVIDER,
                                model=cli.model,
                                calls=result.turns,
                                input_tokens=result.input_tokens,
                                output_tokens=result.output_tokens,
                                cost=Decimal(0),
                            ),
                        ),
                    ),
                )
            except Exception as exc:  # said, and the record below is still written
                say(f"The usage of {what} could not be recorded ({type(exc).__name__})")
        if counted:
            try:
                store.end_coder_process(
                    scope,
                    assignment.id,
                    task_id=task.id,
                    ended=ended,
                    version=version,
                    turns=result.turns,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    changed=len(found.candidates),
                    written=written,
                    refused=refused_count,
                    deleted=found.deleted,
                    outside=outside.tree + outside.git + outside.beside,
                )
            except Exception as exc:  # said: nothing is left to do with it
                say(
                    f"How the Claude Code coder of {what} ended ({ended}) could not be "
                    f"recorded ({type(exc).__name__})"
                )


def _prepare_review(
    store: SQLiteForgeStore,
    scope: Scope,
    claim: Claim,
    assignment: Assignment,
    ledger: SpendingLedger | None,
    clean: Callable[[str], str],
    refused: Callable[[RefusalReason, str], NotRun],
) -> StageRun:
    """Build what the reviewer's run of ``assignment`` is shown, record
    it, and say that this run is a check. No tool is built and nothing is
    put into a registry: a reviewer reads what the harness shows it and
    nothing else.

    Shown, each as untrusted data between delimiter lines that carry a
    token of the request, every line behind a gutter
    (``context.builder``): the requirement, whole, and the diff of the
    change set as it is on disk now, made by the harness from the text
    each file had before the assignment and the text it has now, if that
    is still what the coder's last write left. A file's diff is in it
    whole or not at all, up to ``MAX_REVIEW_DIFF_CHARS``. How many files
    are in it is recorded before the run, and a verdict is stored as
    "about the whole diff" only if all were.

    The checkout's commit is not read again here: a reviewer reads no file
    of the checkout, and every file the diff is made from is compared with
    the hash its last write recorded."""
    what = f"assignment {assignment.id}"
    approval = assignment.approval
    if approval is None:  # pragma: no cover - a stage's assignment is approved
        raise refused("invalid", f"{what} was never approved")
    try:
        review = store.get_review(scope, assignment.id)
        view = assemble(store.list_changes(scope, assignment.id), approval)
    except StorageError as exc:
        raise refused("invalid", exc.message) from exc
    if review is None or review.outcome != "pending" or review.task_id != claim.task.id:
        raise refused("stage_closed", f"the review of {what} is over, or this is not its task")
    diff = review_diff(
        view,
        clean=clean,
        limit=MAX_REVIEW_DIFF_CHARS,
        context=REVIEW_CONTEXT_LINES,
        # The bound is on the text as it is sent, behind its gutter.
        measure=change_frame_chars,
    )
    if not diff.text:
        raise refused(
            "nothing_shown",
            f"nothing of the change set of {what} can be shown to its reviewer: no file's "
            f"diff fits {MAX_REVIEW_DIFF_CHARS} characters as it is sent, no file is as the "
            "change set left it, or a secret could not be taken out of a diff. It has no verdict",
        )
    try:
        token = store.record_shown(
            scope,
            assignment.id,
            task_id=claim.task.id,
            lease_token=claim.lease_token,
            shown_files=diff.shown,
            total_files=diff.total,
            shown_chars=len(diff.text),
            sha256=diff.sha256,
        )
    except ForgeRefused as exc:
        raise refused(exc.reason, exc.message) from exc
    except StorageError as exc:
        raise refused("failed", exc.message) from exc
    work = DelegatedResult(
        task_id=review.work_task_id or "unknown",
        agent_id=assignment.config.roles.coder or "unknown",
        parent_run=1,
        status="completed",
        # A person's text, possibly pasted from anywhere: data, like the diff.
        objective=clean(assignment.requirement),
        result=diff.text,
        to_check=True,
        verdict_token=token,
        kind="change",
        parts_shown=diff.shown,
        parts_total=diff.total,
    )
    return StageRun(
        assignment=assignment.id,
        stage="reviewing",
        tools=frozenset(),
        checking=True,
        shown=(work,),
        spending=ledger,
    )


def _verdict_word(store: SQLiteForgeStore, scope: Scope, assignment_id: str) -> str:
    """The stored verdict as a person is shown it, for the worker's line:
    one of the three words, ``none`` or ``not fully shown``. Compared with
    the change set as it is on disk at this moment, like `forge show`
    (18.12, M2): the bare word is said only of the patch the reviewer's
    run was shown."""
    try:
        review = store.get_review(scope, assignment_id)
    except StorageError:
        return "none (the stored review can't be read)"
    if review is None:
        return "none"
    if review.outcome == "none" and review.why_none:
        return f"none ({review.detail or review.why_none})"
    try:
        assignment = store.get_assignment(scope, assignment_id)
        approval = None if assignment is None else assignment.approval
        now = (
            None
            if approval is None
            else assemble(store.list_changes(scope, assignment_id), approval).sha256
        )
    except (StorageError, OSError):
        now = None
    return review.word_for(now)


def settle_stages(
    settings: Settings,
    scope: Scope,
    say: Callable[[str], None],
    *,
    unopened: frozenset[str] = frozenset(),
) -> None:
    """Let the store move every assignment whose stage's task is over.
    Each by itself: one that can't be settled is said and passed over.

    ``unopened`` are tasks the worker found due in this start and could
    set up no run for (18.12, M3). A review whose task is one of them is
    ended without a verdict by the store, which reads everything else
    itself. Any other task among them is none of Forge's business."""
    path = settings.database_path()
    try:
        if not has_forge_tables(path):
            return
        store = SQLiteForgeStore(path)
        waiting = store.open_stages(scope)
        key = security.open_argument_key(path) if waiting else None
    except StorageError as exc:
        say(f"The assignments of {scope} could not be looked at: {exc.message}")
        return
    for task_id in sorted(unopened):
        try:
            ended = store.end_unopened_review(scope, task_id)
        except StorageError as exc:
            say(f"Task {task_id} could not be looked at as a review's: {exc.message}")
            continue
        if ended is not None:
            say(
                f"Assignment {ended} is ready, verdict: none (no run could be set up for its "
                f"reviewer, so its task {task_id} was cancelled). `vanthor forge show {ended}` "
                "prints what was written"
            )
    for assignment_id in waiting:
        try:
            now = store.settle_stage(scope, assignment_id, digest_key=key)
        except StorageError as exc:
            say(f"Assignment {assignment_id} could not be settled: {exc.message}")
            continue
        if now == "plan_ready":
            say(
                f"Assignment {assignment_id} has a plan, and waits for a person: "
                f"`vanthor forge plan show {assignment_id}`"
            )
        elif now == "reviewing":
            say(
                f"Assignment {assignment_id} has a change set, and a task for its reviewer "
                "is queued: the verdict is stored with the assignment when that task is over"
            )
        elif now == "ready":
            word = _verdict_word(store, scope, assignment_id)
            say(
                f"Assignment {assignment_id} is ready, verdict: {word}. "
                f"`vanthor forge show {assignment_id}` prints it and what was written"
            )
        elif now == "failed":
            say(
                f"Assignment {assignment_id} failed in its stage: `vanthor forge assign show "
                f"{assignment_id}` and `vanthor audit list` say more"
            )
