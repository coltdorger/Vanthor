"""Proposed knowledge: a delegated answer that a person may turn into
project knowledge (ADR-0021, slice 4, section 18).

Agents of one workspace already read the same project knowledge
(ADR-0017). Until this slice only a person could write to it, with
``vanthor knowledge add`` and files they named. This module says how a
model's text may get there, and has no SQL in it. The write that proposes
is in :mod:`vanthor.memory.sqlite_agents` (in ``finish``), the reads and a
person's decision are in :mod:`vanthor.memory.sqlite_proposals`.

**Why this is the careful part of v0.6.** Project knowledge is read by
every later run of every agent of the workspace. A model's text stored
there is in front of all of them until someone removes it: one injected
answer becomes a standing one (ADR-0020, section 12.5, said this of agent
memory, and deferred it for that reason). So:

* **A proposal is not knowledge.** It is a row in a table of its own that
  no retrieval reads. Nothing a run is shown comes from it.
* **A person decides each one.** Accepting stores the document, in the same
  transaction as the decision and its audit record. There is no setting
  that accepts by itself and no command that accepts several.
* **No model proposes.** The harness does, in the write that completes a
  delegated task, when the agent that asked for the work is stored with
  ``propose_knowledge`` (a person's confirmed, audited change of that
  agent). There is no tool for it, and nothing a model writes chooses
  whether a text is proposed, under which title, or with which words: the
  proposal is the answer, whole, or nothing.
* **What is proposed is bounded:** in length (:data:`MAX_PROPOSAL_CHARS`),
  in how many may wait for a person (:data:`MAX_PENDING_PROPOSALS`), and to
  one row per text (a text that was proposed before is not proposed again,
  whatever was decided about it).
* **Where it came from stays with it:** the task and agent that answered,
  the task and agent that asked, the tree's first task, and the SHA-256 of
  the text. The accepted document's source names the proposal.

**What it is not.** A person reading a text before it is stored is a
check, not a proof: a text can be wrong, or written to mislead a later
model in a way its reader does not notice. An accepted text is retrieved
like every other document: as delimited, untrusted reference data.
"""

from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from vanthor.memory.knowledge import clean_text, normalize_text
from vanthor.memory.store import Scope

# Who the audit log names for a proposal the harness stored, and for one
# that was due and was not stored.
PROPOSAL_ACTOR = "proposal"
# The longest answer that is proposed. Well below what a task may answer
# (``MAX_RESULT_CHARS``): a person is to read all of it before deciding.
# A longer answer is not cut to fit: a text with its end missing is a
# different text, and a person would accept something its author did not
# write.
MAX_PROPOSAL_CHARS = 16_000
# How many proposals of one workspace may wait for a person. Past it
# nothing more is proposed until some are decided: a model that produces
# answers can't fill a database with them, and a person is not handed a
# list nobody would read.
MAX_PENDING_PROPOSALS = 50
# How a document that came from a proposal names where it came from.
PROPOSAL_SOURCE_PREFIX: Final = "proposal:"
# A person's reading is the only control between a proposal and project
# knowledge, so a proposal holds only what a terminal draws. Line feed and
# tab are the two characters that are not printable and are shown as
# written. Everything else must be printable and must draw something:
# these are printable and blank (the same set
# ``observability.events.BLANK_CHARACTERS`` names: `memory` can't import
# it, and a test holds the two equal).
_SHOWN_CONTROLS = "\n\t"
_BLANK = frozenset("\u2800\u3164\u115f\u1160\uffa0")
# Printable to Python, and drawn as nothing: the combining grapheme joiner,
# two Khmer inherent vowels, and the variation selectors (Mongolian, the
# sixteen of the BMP and the supplement). A run of variation selectors can
# spell arbitrary bytes that no reader sees.
_NEVER_DRAWN = frozenset("\u034f\u17b4\u17b5")
# The two selectors that mean something to a reader ("as text", "as
# emoji"), and only right after a symbol.
_PRESENTATION = frozenset("\ufe0e\ufe0f")
_PRESENTATION_BASES = frozenset({"So", "Sm"})
_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"

ProposalStatus = Literal["pending", "accepted", "rejected"]
# Why an answer that was due to be proposed was not. ``empty``: nothing is
# left of it once it is cleaned. ``too_long``: past the bound.
# ``not_text``: it holds control characters. ``duplicate``: this exact text
# was proposed before in this workspace. ``queue_full``: as many proposals
# wait for a person as may. ``invalid``: a stored row could not be used.
# ``failed``: the step could not be written.
# ``not_canonical``: putting it in a document's form would change it after
# its secrets were removed (section 18.10, H1). ``nobody_waits``: a person
# cancelled the tree while the task ran, or the task that asked is over or
# went on without this answer (the rule a check has, section 17).
# ``asker_disabled``: the agent that asked is switched off.
ProposalSkip = Literal[
    "empty",
    "too_long",
    "not_text",
    "not_canonical",
    "duplicate",
    "queue_full",
    "nobody_waits",
    "asker_disabled",
    "invalid",
    "failed",
]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Proposal(_Frozen):
    """One proposal. ``text`` was written by a model: untrusted data, to be
    shown delimited and never as an instruction. It is empty once the
    proposal is decided."""

    # Every ID is held to the shape of one: the title of an accepted
    # document is made of two of them, and a row somebody edited must not
    # put a sentence there.
    id: str = Field(pattern=_ID_PATTERN)
    scope: Scope
    # The task whose answer this is, and the agent that gave it.
    task_id: str = Field(pattern=_ID_PATTERN)
    agent_id: str = Field(pattern=_ID_PATTERN)
    # The task that asked for the work, and its agent: the one whose stored
    # configuration says that answers are proposed.
    parent_task_id: str = Field(pattern=_ID_PATTERN)
    parent_agent_id: str = Field(pattern=_ID_PATTERN)
    # The first task of the delegation tree all of this is part of.
    root_task_id: str = Field(pattern=_ID_PATTERN)
    text: str
    # SHA-256 of the text as it was proposed. It stays when the text goes.
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    char_count: int = Field(ge=0)
    status: ProposalStatus
    created_at: datetime
    decided_at: datetime | None = None
    # Who decided it, as the command line names a person (``os:<account>``).
    decided_by: str = ""
    # For an accepted proposal: the document it became.
    document_id: str = ""


def proposal_text(answer: str | None) -> str:
    """``answer`` as a proposal holds it, and as a document would: one line
    ending, one canonical spelling, nothing invisible, no blank edges
    (:func:`~vanthor.memory.knowledge.clean_text`). The same treatment a
    file gets from ``vanthor knowledge add``."""
    return clean_text(normalize_text(answer or "")).strip()


def why_not_text(text: str) -> ProposalSkip | None:
    """Why ``text`` (already through :func:`proposal_text`) can't be
    proposed at all, or None."""
    if not text:
        return "empty"
    if len(text) > MAX_PROPOSAL_CHARS:
        return "too_long"
    if not shown_as_stored(text):
        return "not_text"
    return None


def _selector(ch: str) -> bool:
    point = ord(ch)
    return 0xFE00 <= point <= 0xFE0F or 0xE0100 <= point <= 0xE01EF or 0x180B <= point <= 0x180F


def shown_as_stored(text: str) -> bool:
    """Whether a terminal draws every character of ``text``: what a person
    reads is then what would be stored. False for a control character other
    than line feed and tab (form feed too: it prints as a space), for
    anything Python does not call printable (unassigned and private-use
    code points, surrogates, format characters, unusual spaces), for the
    printable blanks, and for a variation selector anywhere but one
    presentation selector right after a symbol.

    Refused and not stripped: a text with something hidden in it is not a
    text to tidy up and hand to a person. The list of what is never drawn
    is as good as this module's knowledge of Unicode, and no more."""
    previous = ""
    for ch in text:
        if ch in _SHOWN_CONTROLS:
            previous = ch
            continue
        if not ch.isprintable() or ch in _BLANK or ch in _NEVER_DRAWN:
            return False
        if _selector(ch) and (
            ch not in _PRESENTATION
            or not previous
            or unicodedata.category(previous) not in _PRESENTATION_BASES
        ):
            return False
        previous = ch
    return True


def proposal_source(proposal_id: str) -> str:
    """The ``source`` of the document a proposal becomes. It identifies the
    document in its scope, so one proposal is one document."""
    return f"{PROPOSAL_SOURCE_PREFIX}{proposal_id}"


def proposal_title(agent_id: str, task_id: str) -> str:
    """The title of that document: the harness's words, made of two IDs.
    It is what a model is shown as the excerpt's source, so it says that
    an agent wrote the text. Never a text a model chose."""
    return f"answer of agent {agent_id} (task {task_id}), accepted by a person"
