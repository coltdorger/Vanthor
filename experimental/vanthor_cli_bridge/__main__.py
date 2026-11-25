"""``python -m vanthor_cli_bridge`` (needs ``experimental/`` on ``PYTHONPATH``)."""

import sys

from vanthor_cli_bridge.runner import main

if __name__ == "__main__":
    sys.exit(main())
