"""Forge (ADR-0022): engineering assignments on a repository a person
registered.

What is here:

* :mod:`vanthor.forge.checkout` (slice 1): which commit a dedicated
  checkout is at, read from the plain files under its ``.git``. VANTHOR
  never runs git and never writes there.
* :mod:`vanthor.forge.files` (slice 2): reading and writing one file of a
  checkout without following a link anywhere on the way.
* :mod:`vanthor.forge.tools` (slice 2): the file tools of one assignment,
  ``repo_list``, ``repo_read``, ``repo_search`` and ``repo_write``. **Off
  unless switched on**: one module calls the function that makes them
  (``cli/forge_run.py``, slice 3), for one claimed task of one assignment,
  and only where ``VANTHOR_FORGE_RUNS`` is set. It is not set by default:
  whether a model gets file tools at all is the founder's (decision 7).
* :mod:`vanthor.forge.diff` and :mod:`vanthor.forge.changeset` (slice 2):
  the unified diff of an assignment's change set, built by the harness,
  for a person to read and to export as a patch file.

What an assignment *is* and where it is stored are in
:mod:`vanthor.memory.forge` and :mod:`vanthor.memory.sqlite_forge`, and
every command a person types is in ``cli/forge.py``.

This package is at the level of ``agents/``: it imports ``memory``,
``tools`` and ``core``, never the runtime, the settings or the command
line, and only ``cli`` imports it.
"""

from vanthor.forge.checkout import CheckedOut, CheckoutError, checkout_root, read_checked_out

__all__ = ["CheckedOut", "CheckoutError", "checkout_root", "read_checked_out"]
