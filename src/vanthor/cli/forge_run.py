"""What the worker does for a task that belongs to an engineering
assignment (ADR-0022, slice 3, section 17): the one place a run is given
the file tools.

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

What a stage's run is held to, here and not by trust:

* **Only the task a person's approval queued.** The store leads from the
  claimed task to its assignment and stage, and from nothing else: no
  objective, no agent name and no argument makes a task a coder's.
* **Only while the assignment is in that stage**, with the registration it
  was approved with still in place.
* **Only with a model on this machine**, while the founder's decision 5
  (repository text sent to a model provider) is not recorded: the mock
  provider, or Ollama at a loopback address (:func:`provider_refusal`).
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

This module and ``cli/forge.py`` are the only ones that open the forge
store or import the ``forge`` package, and only this one calls
:func:`vanthor.forge.tools.file_tools`.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from vanthor.cli import security
from vanthor.config.settings import Settings, env_name
from vanthor.core.errors import StorageError
from vanthor.forge.checkout import CheckoutError, checkout_root, read_checked_out
from vanthor.forge.tools import file_tools
from vanthor.memory.agents import AgentRecord, Claim
from vanthor.memory.forge import FILE_TOOLS, STAGE_ROLE, RefusalReason
from vanthor.memory.sqlite_forge import (
    ForgeRefused,
    SQLiteForgeStore,
    has_forge_tables,
)
from vanthor.memory.store import Scope
from vanthor.tools.registry import ToolRegistry

# The names a stage's run may be given, and that no other run has.
TOOL_NAMES: frozenset[str] = frozenset(FILE_TOOLS)
# The variable that switches Forge's runs on. Said in every refusal.
SWITCH = env_name("forge_runs")
RUNS_OFF = (
    f"Forge's runs are switched off: {SWITCH} is not set where this runs. Whether a model "
    "gets file tools at all is the founder's decision (ADR-0022, decision 7)"
)


# Where a model may be while decision 5 is open: on this machine.
LOCAL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
PROVIDER_UNDECIDED = (
    "what a file tool reads is sent to the agent's model provider, and whether repository "
    "text may be sent to one is the founder's decision (ADR-0022, decision 5), which is "
    "not recorded. Until it is, an assignment runs only with the mock provider or with "
    "Ollama on this machine"
)


class NotRun(Exception):
    """A claimed task of an assignment that must not be run. ``code`` is
    the task's error code: ``forge_`` and the reason the audit record
    holds."""

    def __init__(self, reason: RefusalReason, message: str) -> None:
        super().__init__(message)
        self.code = f"forge_{reason}"


@dataclass(frozen=True)
class StageRun:
    """What :func:`prepare` set up for one run."""

    assignment: str
    stage: str
    # The tools it registered: all this run may be shown.
    tools: frozenset[str]


def provider_refusal(settings: Settings, agent: AgentRecord) -> str:
    """Why a run of ``agent`` may not be given a file tool because of
    where its model is, or ``""``.

    Whatever a file tool reads is sent to the model provider of the agent
    that reads it. Whether repository text may be sent to a provider at
    all is decision 5 of ADR-0022, and it is the founder's, like decision
    7. Until it is recorded, a stage's run is started only with a model
    that sends nothing off the machine: the mock provider, or Ollama at a
    loopback address. The router is refused as a whole: its routes can
    name any provider.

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
        return (
            f"agent {agent.id} would use Ollama at a host that is not this machine: "
            f"{PROVIDER_UNDECIDED}"
        )
    return f"agent {agent.id} would use the provider {provider}: {PROVIDER_UNDECIDED}"


def prepare(
    settings: Settings, scope: Scope, claim: Claim, registry: ToolRegistry
) -> StageRun | None:
    """Set up the run of ``claim`` if its task is a stage's task: check
    everything above and put the assignment's file tools into ``registry``.
    None for every other task, and nothing was touched. Raises
    :class:`NotRun`."""
    path, task = settings.database_path(), claim.task
    # First only a look, with a store that can't write and no key: most
    # tasks are no stage's, and nothing of Forge may get in their way
    # (review L7). A database this look can't read makes the task an
    # ordinary one: it is then run without any file tool, which is what an
    # ordinary task has.
    try:
        if not has_forge_tables(path):
            return None
        known = SQLiteForgeStore(path, read_only=True).is_stage_task(scope, task.id)
    except StorageError:
        return None
    if not known:
        return None
    # From here on the task is a stage's task, and is run as one or not at
    # all.
    try:
        store = SQLiteForgeStore(path, digest_key=security.open_argument_key(path))
        found = store.stage_of_task(scope, task.id)
    except StorageError as exc:
        raise NotRun("invalid", exc.message) from exc
    if found is None:  # pragma: no cover - a stage's row is never deleted
        return None
    assignment_id, stage = found

    def refused(reason: RefusalReason, message: str) -> NotRun:
        # Recorded, and the assignment fails with it, in one write: a
        # stage whose task was refused would be refused again. The refusal
        # reaches the task whatever becomes of that write.
        with contextlib.suppress(StorageError):
            store.refuse_run(scope, assignment_id, reason, task_id=task.id)
        return NotRun(reason, message)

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
    elsewhere = provider_refusal(settings, claim.agent)
    if elsewhere:
        # Decision 5. A planner's run reads the repository too: what it
        # reads goes where its model is.
        raise refused("provider_not_local", f"{elsewhere}: the {stage} task of {what} was not run")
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
    except ForgeRefused as exc:
        # The store recorded it, and failed the assignment with it.
        raise NotRun(exc.reason, exc.message) from exc
    except StorageError as exc:
        raise refused("failed", exc.message) from exc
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
        assignment=assignment_id, stage=stage, tools=frozenset(tool.name for tool in tools)
    )


def settle_stages(settings: Settings, scope: Scope, say: Callable[[str], None]) -> None:
    """Let the store move every assignment whose stage's task is over.
    Each by itself: one that can't be settled is said and passed over."""
    path = settings.database_path()
    if not has_forge_tables(path):
        return
    try:
        store = SQLiteForgeStore(path)
        waiting = store.open_stages(scope)
        key = security.open_argument_key(path) if waiting else None
    except StorageError as exc:
        say(f"The assignments of {scope} could not be looked at: {exc.message}")
        return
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
        elif now == "ready":
            say(
                f"Assignment {assignment_id} is ready: `vanthor forge show {assignment_id}` "
                "prints what was written for it"
            )
        elif now == "failed":
            say(
                f"Assignment {assignment_id} failed in its stage: `vanthor forge assign show "
                f"{assignment_id}` and `vanthor audit list` say more"
            )
