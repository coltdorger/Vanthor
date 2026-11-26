"""Runs ``vanthor run`` with a model that can't be interrupted (ADR-0018, slice 2).

For the test of the second Ctrl-C. The provider blocks the event loop, so the
clean ending that the first Ctrl-C asks for never gets to run, which is the
situation the second one exists for. Started as a script by the test, never
imported by it.
"""

from __future__ import annotations

import sys
import time

from vanthor.cli import main as cli
from vanthor.gateway.mock import ScriptedMockProvider, final
from vanthor.gateway.provider import ModelRequest, ModelResponse


class Stuck(ScriptedMockProvider):
    async def complete(self, request: ModelRequest) -> ModelResponse:
        print("STUCK", file=sys.stderr, flush=True)
        time.sleep(120)  # blocks the loop: nothing scheduled on it can run
        return await super().complete(request)


if __name__ == "__main__":
    cli.build_scenario = lambda name: Stuck([final("never")])  # type: ignore[assignment]
    sys.exit(cli.main(["run", "x", "--scenario", "slow"]))
