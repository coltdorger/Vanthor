"""Runs ``vanthor agents run-due`` as a worker that dies in the middle of a task (ADR-0020).

For the test of crash recovery. The process claims a task through the real
command, starts its run, and then ends at once from inside the first model
call: no ``finally`` runs, nothing is reported, and the lease is not given
back. That is what a power cut, an out-of-memory kill or ``kill -9`` leaves
behind. Ending itself, instead of being killed by the test, makes the moment
exact and works the same on every platform. Started as a script by the test,
never imported by it.
"""

from __future__ import annotations

import os
import sys

from vanthor.cli import main as cli
from vanthor.gateway.mock import ScriptedMockProvider, final
from vanthor.gateway.provider import ModelRequest, ModelResponse

EXIT_DIED = 77


class Dying(ScriptedMockProvider):
    async def complete(self, request: ModelRequest) -> ModelResponse:
        print("DYING", file=sys.stderr, flush=True)
        os._exit(EXIT_DIED)


if __name__ == "__main__":
    cli.build_provider = lambda config: Dying([final("never")])  # type: ignore[assignment]
    sys.exit(cli.main(["agents", "run-due", "--lease-seconds", "5"]))
