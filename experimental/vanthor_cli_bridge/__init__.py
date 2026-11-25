"""EXPERIMENTAL: use a locally installed coding-agent CLI as a model backend (ADR-0015).

This package is a recorded exception to ADR-0010 and to the "no subprocess in
``src/``" rule, and it is kept out of the ``vanthor`` package for that reason:

* it lives in ``experimental/``, not ``src/``, and is not part of the wheel;
* it imports VANTHOR's public gateway types, and VANTHOR never imports it;
* nothing registers it. It is used only by constructing
  :class:`CliBridgeProvider` in code, or through the runner in
  :mod:`vanthor_cli_bridge.runner`, which refuses to start unless
  ``VANTHOR_EXPERIMENTAL_CLI_BRIDGE=1`` is set.

Read the README next to this file before using it.
"""

from vanthor_cli_bridge.backends import BACKENDS, Backend
from vanthor_cli_bridge.provider import CliBridgeProvider
from vanthor_cli_bridge.runner import OPT_IN_ENV

__all__ = ["BACKENDS", "OPT_IN_ENV", "Backend", "CliBridgeProvider"]
