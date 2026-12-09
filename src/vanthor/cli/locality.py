"""Where a workspace's content may go: the local-only mark (ADR-0024,
section 9.4).

A person marks a workspace with ``vanthor policy providers local-only``.
From then on nothing in that workspace starts with a model that is not on
this machine: not ``vanthor run``, not a background run, not
``vanthor chat`` and not its evaluation. An embedding server at another
address is refused the same way, because it would be sent every line.

What counts as "on this machine" is what counts for Forge's repositories
(ADR-0022, decision 64, and ``cli.forge_run.provider_refusal``): the mock
provider, and Ollama at a loopback address. Everything else is not: a
hosted provider, a named endpoint (also one at a loopback address, until
decision 6 of ADR-0024 is confirmed), and the router or a chain as a whole,
because a route can name any provider. So a marked workspace has no chain.

This module only narrows. Nothing here can clear the mark, and no setting
is read to decide it: the mark is a stored fact, written by one command
with an audit record (:mod:`vanthor.memory.sqlite_marks`).

One thing the mark can't see, as nothing in VANTHOR can (decision 12): a
local server that itself forwards to a hosted model.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from vanthor.config.settings import Settings
from vanthor.memory.sqlite_marks import read_local_only

LOCAL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
MARKED = "this workspace is marked local-only (`vanthor policy providers show`)"


def ollama_is_local(settings: Settings) -> bool:
    try:
        host = urlsplit(settings.ollama_base_url).hostname or ""
    except ValueError:
        return False
    return host.lower() in LOCAL_HOSTS


def on_this_machine(settings: Settings, provider: str | None = None) -> bool:
    """Whether the provider these settings name sends nothing off this
    machine, as far as VANTHOR can tell."""
    name = settings.provider if provider is None else provider
    if name == "mock":
        return True
    return name == "ollama" and ollama_is_local(settings)


def is_local_only(settings: Settings) -> bool:
    """Whether this workspace is marked. Raises ``StorageError`` when the
    database can't be read: unreadable is never "not marked"."""
    return read_local_only(settings.database_path(), settings.scope())


def provider_refusal(settings: Settings, *, scripted: bool = False) -> str:
    """Why a run with these settings may not start in this workspace
    because of where its model is, or ``""``. ``scripted``: the model is a
    scripted mock, whatever the settings name."""
    if scripted or on_this_machine(settings) or not is_local_only(settings):
        return ""
    if settings.provider == "ollama":
        uses = "Ollama at a host that is not this machine"
    else:
        uses = f"the provider {settings.provider}"
    return (
        f"{MARKED}, and this run would use {uses}. Only the mock provider and Ollama at a "
        "loopback address run here. Nothing was sent"
    )


def embedding_refusal(settings: Settings) -> str:
    """Why these settings' embedding server may not be sent this
    workspace's text, or ``""``."""
    if settings.embedding_model is None or ollama_is_local(settings):
        return ""
    if not is_local_only(settings):
        return ""
    return (
        f"{MARKED}, and VANTHOR_EMBEDDING_MODEL would send its text to an embedding server "
        "that is not on this machine. Unset it, or point VANTHOR_OLLAMA_BASE_URL at this "
        "machine. Nothing was sent"
    )
