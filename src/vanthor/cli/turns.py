"""Which wiring a turn of ``run`` and ``chat`` is built by (ADR-0032).

``True``: the turn service, :mod:`vanthor.application.turn`. ``False``: the
wiring the command had before, still written out next to it. This constant
is the way back while Phase 2 moves things, and the only thing that chooses.
One turn is built by one of them, never by both.

It is not a setting: which of the two runs is nothing a person using
VANTHOR has a reason to pick. It goes, with the old wiring, in item A6.
"""

from __future__ import annotations

TURN_SERVICE = True
