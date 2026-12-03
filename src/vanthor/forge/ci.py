"""What CI reported, as text for a person and for the coder of a fix
round (ADR-0022, sections 6, 12 and 21.5). Pure functions: nothing here
reads a file or opens a connection.

**Everything this module is handed came from outside.** The names of
workflows, jobs and steps are whatever the repository's workflow file
says. A log is the output of code a model wrote, run on a CI runner, and
of everything that code ran: it can hold anything, including text written
to look like instructions and anything the runner's environment held. So,
before a character of it is stored, shown or put into a model's context:

1. **It is made plain** (:func:`log_text`): GitHub's timestamps and
   terminal colour sequences are dropped, and every character that is not
   printable ASCII or a line feed becomes ``?``. A log can't hide a line,
   reorder one or draw over the screen, and what is hashed is what is
   read. **This comes first, on the whole text**, because it moves
   characters together: a secret that an escape sequence or a timestamp
   stood in the middle of is one piece only after it.
2. **Known secrets are taken out**, by the function the caller hands in,
   which knows this machine's. It is made by :func:`known_secrets`, which
   looks for each secret as it is and as step 1 would have left it.
3. **What looks like a credential is taken out** (:func:`scrub`): by
   shape, for the ones this machine does not know. A CI log may echo a
   token of the repository's own.
4. **Only then is it cut**: a name to its first characters, a log to its
   end, because the end of a log is where a failure is, and all of it to
   at most :data:`~vanthor.memory.forge.MAX_CI_FAILURE_CHARS` characters.

**The order is the rule, and :func:`failure_text` is the one place that
applies it** (ADR-0022, decision 139). Nothing is cut before step 2 and 3
have seen all of it: a cut can leave the first or the last characters of
a secret, which no clean recognises afterwards. And nothing changes the
text after them but a cut and the harness's own words around it: a
change after a clean can put together what the clean saw in two pieces.

None of this makes the text safe to obey. It is shown to a model as
delimited data, by a harness whose run can do only what its approval
allows (section 12).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from vanthor.forge.github import MAX_FAILED_STEPS, MAX_NAME_CHARS, FailedJob, plain_name
from vanthor.memory.forge import MAX_CI_FAILURE_CHARS

REMOVED: Final = "[secret removed]"
# How long one line of a known secret of several lines must be to be
# looked for by itself (:func:`known_secrets`).
_MIN_SECRET_LINE: Final = 16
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
    # The end of a private key whose beginning is not there.
    re.compile(r"(?:^[A-Za-z0-9+/=]{16,}\n)+-----END [A-Z ]*PRIVATE KEY-----", re.MULTILINE),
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
    """``text`` without what has the shape of a credential. For the
    secrets this machine does not know (the known ones are the caller's
    to take out, before this). A filter, not a guarantee."""
    for shape in _SHAPES:
        text = shape.sub(REMOVED, text)
    return _NAMED.sub(lambda found: found.group(1) + REMOVED, text)


def known_secrets(secrets: Iterable[str]) -> list[str]:
    """``secrets`` as they are to be looked for in text that
    :func:`log_text` or :func:`~vanthor.forge.github.plain_name` has made
    plain: each as it is, and each as those two would have left it (a
    secret of several lines is on one line in a job's name, and a
    character that is not ASCII is a ``?``). For the function that takes
    known secrets out of CI text, which runs after the text was made
    plain."""
    forms: list[str] = []
    for secret in secrets:
        if not secret:
            continue
        on_one_line = " ".join(secret.split())
        # A secret of several lines (a key) is also looked for line by
        # line: in a log each of its lines has a timestamp before it, or
        # whatever else the program that printed it wrote there. Only
        # lines long enough not to be ordinary words.
        lines = [line.strip() for line in secret.splitlines()]
        lines = [line for line in lines if len(line) >= _MIN_SECRET_LINE] if len(lines) > 1 else []
        for form in (secret, log_text(secret), on_one_line, log_text(on_one_line), *lines):
            if form.strip() and form not in forms:
                forms.append(form)
    return forms


def cleaned(text: str, clean: Callable[[str], str]) -> str:
    """``text`` from a CI runner, whole, through the three steps in their
    order: made plain, then ``clean`` (this machine's known secrets, see
    :func:`known_secrets`), then the shapes. **Not cut**: the caller cuts
    what this returns, and changes nothing else of it."""
    return scrub(clean(log_text(text)))


def _tail(text: str, limit: int) -> str:
    """The end of ``text`` in at most ``limit`` characters, from the
    start of a line where one is near."""
    text = text.strip("\n")
    if len(text) <= limit:
        return text
    cut = text[len(text) - limit :]
    first, _, rest = cut.partition("\n")
    return rest if rest and len(first) < 400 else cut


@dataclass(frozen=True)
class Failure:
    """What CI reported, as it is stored, and what of it found room."""

    text: str
    # How many failed jobs are named in the text, of how many were handed
    # in, and how many of the logs that were handed in are in it.
    jobs_listed: int
    logs_listed: int


def failure_text(
    jobs: Sequence[FailedJob],
    counted: int,
    logs: Mapping[int, str],
    clean: Callable[[str], str],
    *,
    limit: int = MAX_CI_FAILURE_CHARS,
) -> Failure:
    """What is stored as "what CI reported": the failed jobs with their
    workflow, how each ended and its failed steps, and under each the end
    of its log, if one was read.

    **Everything handed in is as GitHub answered it, whole**: the names
    of ``jobs`` and the texts of ``logs`` (decoded, nothing more).
    ``clean`` takes this machine's known secrets out
    (:func:`known_secrets`). This function is the one place the order of
    the module's text is applied: every name and every log goes through
    :func:`cleaned` whole, and is cut after. What is put together here is
    cut pieces and the harness's own words, and nothing changes it again.

    At most ``limit`` characters, plain ASCII, never empty. **Names and
    logs have a budget each**, so that long names can't crowd a log out:
    with logs, the names get half. Jobs are listed while they fit, and a
    line says how many of how many are (the jobs whose log was read come
    first, so a log is never left out for its job's name)."""

    def name(raw: str) -> str:
        return cleaned(plain_name(raw), clean)[:MAX_NAME_CHARS] or "(no name)"

    texts = {
        job.job_id: text
        for job in jobs
        if (text := cleaned(logs.get(job.job_id, ""), clean).strip("\n")).strip()
    }
    budget = limit // 2 if texts else limit
    # One job's lines are cut so that the ones whose log was read fit.
    one = max(200, budget // max(1, len(texts)) - 2) if texts else budget
    heads: list[tuple[int, str]] = []
    used = 0
    for job in sorted(jobs, key=lambda job: job.job_id not in texts):
        steps = "; ".join(name(step) for step in job.steps[:MAX_FAILED_STEPS])
        head = (
            f"job: {name(job.name)} (workflow: {name(job.workflow)}), ended: "
            f"{name(job.conclusion)}\nfailed step(s): {steps or '(GitHub named no failed step)'}"
        )[:one]
        if heads and used + len(head) + 2 > budget:
            break
        heads.append((job.job_id, head))
        used += len(head) + 2
    total = max(counted, len(jobs))
    note = (
        f"{total} job(s) did not pass; {len(heads)} of them are listed here."
        if total > len(heads)
        else ""
    )
    if not jobs:
        note = "A workflow run did not pass, and GitHub listed no failed job of it."
    with_log = [job_id for job_id, _head in heads if job_id in texts]
    opening = "end of its log:\n"
    left = limit - used - len(note) - 2 - (len(opening) + 2) * len(with_log)
    share = max(0, left) // max(1, len(with_log))
    parts: list[str] = []
    listed = 0
    for job_id, head in heads:
        parts.append(head)
        if job_id in with_log and share >= 200:
            parts.append(opening + _tail(texts[job_id], share))
            listed += 1
    if note:
        parts.append(note)
    # Cut pieces and the harness's words: cut once more, never changed.
    return Failure("\n\n".join(parts)[:limit].rstrip("\n"), len(heads), listed)
