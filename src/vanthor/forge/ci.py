"""What CI reported, as text for a person and for the coder of a fix
round (ADR-0022, sections 6, 12 and 21.5). Pure functions: nothing here
reads a file or opens a connection.

**Everything this module is handed came from outside.** The names of
workflows, jobs and steps are whatever the repository's workflow file
says. A log is the output of code a model wrote, run on a CI runner, and
of everything that code ran: it can hold anything, including text written
to look like instructions and anything the runner's environment held. So,
before a character of it is stored, shown or put into a model's context:

1. **Known secrets are taken out** by the caller, which knows this
   machine's (the redaction every stored text goes through), before
   anything else changes the bytes they would be found by.
2. **It is made plain** (:func:`log_text`): GitHub's timestamps and
   terminal colour sequences are dropped, and every character that is not
   printable ASCII or a line feed becomes ``?``. A log can't hide a line,
   reorder one or draw over the screen, and what is hashed is what is
   read.
3. **What looks like a credential is taken out** (:func:`scrub`): by
   shape, for the ones this machine does not know. A CI log may echo a
   token of the repository's own.
4. **It is cut** to the end (:func:`failure_text`), because the end of a
   log is where a failure is, to at most
   :data:`~vanthor.memory.forge.MAX_CI_FAILURE_CHARS` characters in all.

None of this makes the text safe to obey. It is shown to a model as
delimited data, by a harness whose run can do only what its approval
allows (section 12).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Final

from vanthor.forge.github import FailedJob
from vanthor.memory.forge import MAX_CI_FAILURE_CHARS

REMOVED: Final = "[secret removed]"
# The timestamp GitHub writes before every line of a job's log.
_TIMESTAMP = re.compile(r"(?m)^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ?")
# Terminal sequences: colours, cursor moves, window titles.
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
# What a credential looks like, by its shape. Not a list of everything
# secret: the ones a CI log is most likely to echo. Each match is
# replaced whole.
_SHAPES: Final[tuple[re.Pattern[str], ...]] = (
    # GitHub's tokens: classic, fine-grained, OAuth, app, refresh.
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,255}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,255}\b"),
    # Keys of model providers and of other common services.
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,255}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,255}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{35}\b"),
    # A JSON Web Token: three base64url parts, the first a JSON object.
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    # A private key, whole or cut off.
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL
    ),
    # A credential in a URL: scheme://user:password@host.
    re.compile(r"(?<=://)[^/\s:@]{1,255}:[^/\s@]{1,255}(?=@)"),
)
# A header or an assignment that names what follows as a secret:
# "Authorization: Bearer ...", "password=...", "API_KEY: ...". The name
# stays, the value goes.
_NAMED = re.compile(
    r"(?i)\b((?:authorization|[a-z0-9_.-]{0,40}"
    r"(?:password|passwd|secret|token|credential|api[_-]?key|access[_-]?key|private[_-]?key)"
    r"[a-z0-9_.-]{0,40})"
    r"[\"']?\s*[:=]\s*[\"']?(?:(?:bearer|basic|token)\s+)?)([^\s\"',;]{6,})"
)


def log_text(text: str) -> str:
    """A log made plain: line feeds only, without GitHub's timestamps and
    without terminal sequences, and with ``?`` in the place of every
    character that is not printable ASCII (a tab becomes a space)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _ESCAPE.sub("", _TIMESTAMP.sub("", text)).replace("\t", " ")
    return "".join(ch if ch == "\n" or " " <= ch <= "~" else "?" for ch in text)


def scrub(text: str) -> str:
    """``text`` without what has the shape of a credential. The caller
    took this machine's known secrets out first; this is for the ones it
    does not know, and it is a filter, not a guarantee."""
    for shape in _SHAPES:
        text = shape.sub(REMOVED, text)
    return _NAMED.sub(lambda found: found.group(1) + REMOVED, text)


def _tail(text: str, limit: int) -> str:
    """The end of ``text`` in at most ``limit`` characters, from the
    start of a line where one is near."""
    text = text.strip("\n")
    if len(text) <= limit:
        return text
    cut = text[len(text) - limit :]
    first, _, rest = cut.partition("\n")
    return rest if rest and len(first) < 400 else cut


def failure_text(
    jobs: Sequence[FailedJob],
    counted: int,
    logs: Mapping[int, str],
    *,
    limit: int = MAX_CI_FAILURE_CHARS,
) -> str:
    """What is stored as "what CI reported": the failed jobs with their
    workflow, how each ended and its failed steps, and under each the end
    of its log, if one was read. ``logs`` are already cleaned
    (:func:`log_text`, :func:`scrub`). At most ``limit`` characters: the
    names first, and what is left is shared between the logs, each cut to
    its end. Plain ASCII, and never empty for a failure."""
    heads = []
    for job in jobs:
        steps = "; ".join(job.steps) or "(GitHub named no failed step)"
        heads.append(
            f"job: {job.name} (workflow: {job.workflow}), ended: {job.conclusion}\n"
            f"failed step(s): {steps}"
        )
    note = (
        f"{counted} job(s) did not pass; the first {len(jobs)} are listed."
        if counted > len(jobs)
        else ""
    )
    if not heads:
        heads = ["A workflow run did not pass, and GitHub listed no failed job of it."]
    with_logs = [job.job_id for job in jobs if logs.get(job.job_id, "").strip()]
    fixed = sum(len(head) + 2 for head in heads) + len(note) + 2
    share = max(0, limit - fixed - 40 * len(with_logs)) // max(1, len(with_logs))
    parts = []
    for job, head in zip(jobs, heads, strict=False):
        parts.append(head)
        if job.job_id in with_logs and share >= 200:
            parts.append("end of its log:\n" + _tail(logs[job.job_id], share))
    if not jobs:
        parts = heads
    if note:
        parts.append(note)
    return scrub(log_text("\n\n".join(parts)))[:limit].rstrip("\n")
