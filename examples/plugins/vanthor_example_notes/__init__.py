"""An example VANTHOR plugin (ADR-0018).

A plugin is a top-level Python package with two things in it:

* ``vanthor-plugin.json``, the manifest. It is data, and VANTHOR reads it
  without running this file: to show a person what the plugin wants before
  they enable it, and to check at every load that nothing has changed since.
* a ``register(setup)`` function, here, that returns the tools the manifest
  declares: the same names, the same risk, the same approval flag. Anything
  else is refused and none of the plugin's tools are registered.

``register`` is handed a :class:`~vanthor.plugins.PluginSetup`: the plugin's
name and the configuration a person set for this workspace. It is not handed
the registry, the policy or the runtime. Each tool handler gets its validated
arguments and a ``ToolContext`` with the IDs of the call it is serving.

To try it::

    export PYTHONPATH=examples/plugins
    export VANTHOR_PLUGIN_MODULES=vanthor_example_notes
    vanthor plugins show example-notes
    vanthor plugins enable example-notes
    vanthor run "try the plugin" --scenario plugin-demo

Both tools are harmless on purpose. ``example_notes_remember`` keeps its
notes in a list in this module, so they are gone when the process ends. It
is declared ``local_write`` and ``requires_approval`` so that the example
shows the approval path too.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from vanthor.core.errors import ToolExecutionError
from vanthor.plugins import PluginSetup
from vanthor.tools import RiskLevel, Tool, ToolContext

# Kept per workspace, so that two workspaces in one process share nothing.
_NOTES: dict[tuple[str, str], list[str]] = {}
MAX_NOTES = 100


class WordCountArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(description="The text to count.", max_length=100_000)


class RememberArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(description="The note to keep.", min_length=1, max_length=100_000)


def register(setup: PluginSetup) -> list[Tool]:
    max_chars = int(setup.config.get("max_chars", 2000))

    def check(text: str) -> None:
        if len(text) > max_chars:
            # A ToolExecutionError's message goes back to the model, so it
            # can shorten the text and try again.
            raise ToolExecutionError(f"the text is longer than {max_chars} characters")

    def word_count(arguments: WordCountArgs, context: ToolContext) -> dict[str, int]:
        check(arguments.text)
        return {"words": len(arguments.text.split()), "characters": len(arguments.text)}

    def remember(arguments: RememberArgs, context: ToolContext) -> dict[str, int]:
        check(arguments.note)
        notes = _NOTES.setdefault((context.user_id, context.workspace_id), [])
        if len(notes) >= MAX_NOTES:
            raise ToolExecutionError(f"there are already {MAX_NOTES} notes")
        notes.append(arguments.note)
        return {"notes": len(notes)}

    return [
        Tool(
            name="example_notes_word_count",
            description="Count the words and characters of a text.",
            args_model=WordCountArgs,
            handler=word_count,
        ),
        Tool(
            name="example_notes_remember",
            description="Keep a short note in memory for the rest of this process.",
            args_model=RememberArgs,
            handler=remember,
            risk=RiskLevel.LOCAL_WRITE,
            requires_approval=True,
        ),
    ]
