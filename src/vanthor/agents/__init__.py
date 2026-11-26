"""Agents working together (ADR-0021): what one agent's run may ask of
another agent.

This package is the first code below the command line that can cause a task
to be queued (ADR-0020, decision 12). It is kept small for that reason. It
holds the ``delegate`` tool and nothing that decides: who may be delegated
to, what the child may do and how much work may come of it are decided by
the queue's store, under its write lock, from what a person stored
(:mod:`vanthor.memory.delegation`). The tool here only carries a model's
request to that store and the store's answer back.

It imports ``tools``, ``memory`` (only :mod:`vanthor.memory.delegation` and
the scope) and ``core``. It does not import the runtime: the worker builds
the tool for one claimed task and hands the runtime a registry, as with
every other tool.
"""

from vanthor.agents.delegation import DelegateArguments, delegate_tool

__all__ = ["DelegateArguments", "delegate_tool"]
