"""Contract-suite drivers for the experimental CLI bridge (ADR-0015).

They live here, not in ``tests/contract/drivers.py``, so the bridge stays out
of the list of providers VANTHOR ships. Each one scripts ``fake_cli.py`` by
writing reply files into a temporary state directory.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import TracebackType
from typing import Any, ClassVar, Self

from tests.contract.drivers import (
    FINAL_ANSWER,
    OBJECTIVE,
    TOOL_ARGUMENTS,
    TOOL_NAME,
    Failure,
    Malformation,
    ProviderDriver,
)
from vanthor.gateway.provider import ModelProvider
from vanthor_cli_bridge import CliBridgeProvider
from vanthor_cli_bridge.protocol import REQUEST_MARKER

FAKE_CLI = Path(__file__).with_name("fake_cli.py")


class FakeCli:
    """A scripted fake CLI: a state directory plus the command that runs it."""

    def __init__(self, state: Path) -> None:
        self.state = state
        (state / "queue").mkdir(parents=True, exist_ok=True)
        self._primed = 0

    @property
    def command(self) -> tuple[str, ...]:
        return (sys.executable, str(FAKE_CLI), str(self.state))

    def prime(self, **step: Any) -> None:
        self._primed += 1
        path = self.state / "queue" / f"{self._primed:04d}.json"
        path.write_text(json.dumps(step), encoding="utf-8")

    def prime_reply(self, reply: dict[str, Any] | str, **extra: Any) -> None:
        self.prime(reply=reply if isinstance(reply, str) else json.dumps(reply), **extra)

    def requests(self) -> list[dict[str, Any]]:
        files = sorted((self.state / "requests").glob("*.json"))
        return [json.loads(f.read_text(encoding="utf-8")) for f in files]

    def last_request_json(self) -> dict[str, Any]:
        """The request document the bridge put on the last line of its prompt."""
        stdin: str = self.requests()[-1]["stdin"]
        document: dict[str, Any] = json.loads(stdin.rsplit(REQUEST_MARKER, 1)[1])
        return document


class _CliBridgeDriver(ProviderDriver):
    backend: ClassVar[str]
    failures = frozenset(Failure)
    malformations = frozenset(Malformation)

    # What the CLI would say for each failure. The bridge classifies by this text.
    _ERRORS: ClassVar[dict[Failure, str]] = {
        Failure.RATE_LIMITED: "API Error: 429 rate limit exceeded",
        Failure.SERVER_ERROR: "API Error: 529 Overloaded",
        Failure.CONNECTION_REFUSED: "API Error: Connection error.",
        Failure.UNAUTHORIZED: "Invalid API key · Please run /login",
    }

    def __init__(self) -> None:
        self._directory = tempfile.TemporaryDirectory(prefix="vanthor-fake-cli-")
        self.cli = FakeCli(Path(self._directory.name))
        self._timeout = 30.0

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._directory.cleanup()

    def __enter__(self) -> Self:
        return self

    @property
    def provider(self) -> ModelProvider:
        return CliBridgeProvider(
            self.backend,
            command=self.cli.command,
            accept_unverified_tool_isolation=True,
            timeout_seconds=self._timeout,
        )

    def prime_text_answer(self) -> str:
        self.cli.prime_reply({"type": "final", "text": "Hello from the fake CLI."})
        return "Say hello."

    def prime_tool_call(self) -> str:
        self.cli.prime_reply(
            {"type": "tool_use", "calls": [{"name": TOOL_NAME, "arguments": TOOL_ARGUMENTS}]}
        )
        return OBJECTIVE

    def prime_answer_after_tool(self) -> None:
        self.cli.prime_reply({"type": "final", "text": FINAL_ANSWER})

    def tool_results_seen(self) -> list[str]:
        messages = self.cli.last_request_json()["messages"]
        return [r["content"] for m in messages for r in m.get("tool_results", ())]

    def prime_failure(self, failure: Failure) -> None:
        if failure is Failure.TIMEOUT:
            self._timeout = 1.0
            self.cli.prime(hang=True)
        elif failure is Failure.BAD_REQUEST:
            self.cli.prime(stderr="error: unknown option '--tools'", exit=2)
        else:
            self.cli.prime(error=self._ERRORS[failure])

    def prime_malformed(self, malformation: Malformation) -> None:
        if malformation is Malformation.NOT_JSON:
            self.cli.prime_reply("Sure! The answer is 425.")
        elif malformation is Malformation.WRONG_SHAPE:
            self.cli.prime_reply({"unexpected": ["shape"]})
        else:
            self.cli.prime_reply(
                {"type": "tool_use", "calls": [{"name": TOOL_NAME, "arguments": [1, 2, 3]}]}
            )


class ClaudeBridgeDriver(_CliBridgeDriver):
    id = "cli-bridge-claude"
    backend = "claude"


class CodexBridgeDriver(_CliBridgeDriver):
    id = "cli-bridge-codex"
    backend = "codex"


BRIDGE_DRIVERS: tuple[type[_CliBridgeDriver], ...] = (ClaudeBridgeDriver, CodexBridgeDriver)
