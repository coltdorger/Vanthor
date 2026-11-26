"""Forge (ADR-0022): engineering assignments on a repository a person
registered.

Slice 1 holds one thing here: reading which commit a dedicated checkout is
at, from the plain files under its ``.git`` (:mod:`vanthor.forge.checkout`).
VANTHOR never runs git and never writes there. What an assignment *is* and
where it is stored are in :mod:`vanthor.memory.forge` and
:mod:`vanthor.memory.sqlite_forge`, and every command a person types is in
``cli/forge.py``.

This package is at the level of ``agents/``: it imports ``memory`` and
``core`` (and, from the slice that adds file tools, ``tools``), never the
runtime, the settings or the command line, and only ``cli`` imports it. It
holds no tool yet, and nothing in it is reachable from a run.
"""

from vanthor.forge.checkout import CheckedOut, CheckoutError, checkout_root, read_checked_out

__all__ = ["CheckedOut", "CheckoutError", "checkout_root", "read_checked_out"]
