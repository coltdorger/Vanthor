"""Launcher for the experimental CLI bridge (ADR-0015).

``experimental/`` is deliberately not an installed package, so
``python -m vanthor_cli_bridge`` only works with ``experimental/`` on
``PYTHONPATH``. Running this file needs no such setup, because Python puts a
script's own directory on the import path::

    uv run python experimental/run_cli_bridge.py run "..." --backend claude
"""

import sys

from vanthor_cli_bridge.runner import main

if __name__ == "__main__":
    sys.exit(main())
