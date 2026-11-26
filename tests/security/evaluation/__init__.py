"""The security evaluation suite (ADR-0018 slice 3, ADR-0019).

Adversarial plugins and adversarial tool output, run against the real plugin
host and the real runtime. Every test says in its docstring which of two
things it shows:

* **GUARANTEED**: the harness prevents it, and the test fails if it stops
  doing so.
* **NOT PREVENTED**: a documented limit of a process boundary that is not a
  sandbox. The test shows the limit is real, so that SECURITY.md can't claim
  more than is true, and it fails on the day the limit is closed, which is
  the day to update the documentation.

``test_evaluation_coverage.py`` holds the list of what is covered and checks
it against the tests that exist.
"""
