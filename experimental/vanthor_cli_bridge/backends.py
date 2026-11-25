"""The two supported CLIs: their fixed flags and how to read their output.

A :class:`Backend` knows three things about one CLI:

* the **fixed argument list** that runs it once, non-interactively, with its
  own tools switched off (ADR-0015 lists the source for every flag);
* which extra **environment variables** it needs to find its saved login;
* how to turn the process's **exit code and output** into the model's reply
  text and token counts, or into the right VANTHOR error.

The CLIs' own tools must stay off. These programs are agents with shell and
file tools, and VANTHOR's permission policy must remain the only way a tool
runs. So besides the flags, each backend checks the CLI's output for evidence
that it used a tool anyway, and fails the call if it finds any.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

from vanthor.core.errors import InvalidModelResponse, ProviderError
from vanthor.core.messages import MAX_TOKEN_COUNT, Usage
from vanthor.gateway.adapter_support import clip_detail, strict_json_loads
from vanthor_cli_bridge.process import ProcessResult

# Replaces Claude Code's own coding-agent system prompt. A constant: nothing
# from a request is ever placed in argv.
_CLAUDE_SYSTEM_PROMPT = (
    "You are a text completion backend for an agent harness. You have no tools. "
    "Follow the instructions in the user message exactly and reply with a single JSON object."
)

# Signs that the same call might work a moment later. Best effort: the CLIs
# report failures as prose, not as status codes. Anything unrecognized is
# treated as permanent, so a real problem is shown instead of retried.
_TRANSIENT = re.compile(
    r"rate.?limit|overloaded|too many requests|temporar|timed?[ -]?out|"
    r"connection (error|refused|reset|closed)|econn|network|stream disconnected|"
    r"server.?error|service unavailable|bad gateway|\b(408|425|429|5\d\d)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CliOutput:
    """What one successful CLI run produced."""

    text: str
    usage: Usage


class Backend(ABC):
    """One supported CLI."""

    name: ClassVar[str]
    executable: ClassVar[str]
    # Names of environment variables this CLI reads to find its own config.
    environment: ClassVar[tuple[str, ...]] = ()
    install_hint: ClassVar[str]
    # True only when every one of the CLI's own tools has a documented off
    # switch that this backend sets, AND a run of the real CLI was seen to
    # start with no tools. A backend without it is refused unless the caller
    # explicitly accepts the gap (ADR-0015).
    tool_isolation_verified: ClassVar[bool] = False
    tool_isolation_gap: ClassVar[str] = ""

    @abstractmethod
    def arguments(self, model: str | None) -> list[str]:
        """The fixed flags for one non-interactive, tool-less run."""

    @abstractmethod
    def interpret(self, result: ProcessResult) -> CliOutput:
        """Read a finished run. Raises ProviderError or InvalidModelResponse."""

    # ------------------------------------------------------------ shared
    def _failure(self, detail: str, *, returncode: int) -> ProviderError:
        detail = clip_detail(detail)
        message = f"the {self.name} CLI failed (exit code {returncode})"
        if detail:
            message += f": {detail}"
        # A negative code means the process was killed by a signal, which says
        # nothing about the request. The prompt had been sent by then, so the
        # provider may have done work nobody saw the counts for (ADR-0012).
        killed = returncode < 0
        return ProviderError(
            message, retryable=killed or bool(_TRANSIENT.search(detail)), unmetered=killed
        )

    def _used_a_tool(self, what: str) -> ProviderError:
        return ProviderError(
            f"the {self.name} CLI reported using its own tools ({clip_detail(what)}). "
            "The bridge requires them to be off, so this reply is discarded",
            retryable=False,
        )


def _token_count(value: object) -> int:
    """A missing or nonsensical count is 0, which VANTHOR reads as "not reported"."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _usage(input_tokens: int, output_tokens: int) -> Usage:
    """Counts too large to be real reject the reply, as in every adapter (ADR-0011)."""
    if input_tokens > MAX_TOKEN_COUNT or output_tokens > MAX_TOKEN_COUNT:
        raise InvalidModelResponse("the CLI reported an impossible token count")
    return Usage(input_tokens=input_tokens, output_tokens=output_tokens)


def _stderr_text(result: ProcessResult) -> str:
    return result.stderr.decode("utf-8", errors="replace")


class ClaudeBackend(Backend):
    """Claude Code in print mode: ``claude -p --output-format json``."""

    name = "claude"
    executable = "claude"
    environment = ("CLAUDE_CONFIG_DIR",)
    install_hint = "install Claude Code and sign in by running `claude` once"
    # `--tools ""` is documented to disable all built-in tools, and Claude Code
    # 2.1.332 run with these flags reported `"tools": []` and no MCP servers.
    tool_isolation_verified = True

    def arguments(self, model: str | None) -> list[str]:
        arguments = [
            "-p",  # print mode: one answer, then exit. The prompt comes from stdin.
            "--output-format",
            "json",
            "--tools",
            "",  # no built-in tools (Bash, Read, Edit, WebFetch, ...)
            "--disallowedTools",
            "mcp__*",  # --tools does not cover MCP tools, so deny those too
            "--strict-mcp-config",  # and load no MCP servers at all
            "--safe-mode",  # no hooks, plugins, skills, CLAUDE.md or memory
            "--disable-slash-commands",
            "--permission-mode",
            "dontAsk",  # anything that would ask for permission is denied
            "--max-turns",
            "1",  # an answer needs one turn, and a tool round trip would need two
            "--no-session-persistence",
            "--system-prompt",
            _CLAUDE_SYSTEM_PROMPT,
        ]
        if model is not None:
            arguments += ["--model", model]
        return arguments

    def interpret(self, result: ProcessResult) -> CliOutput:
        try:
            data = strict_json_loads(result.stdout)
        except ValueError as exc:
            if result.returncode != 0:
                # Typically a usage error: an old CLI that lacks one of the flags.
                raise self._failure(_stderr_text(result), returncode=result.returncode) from exc
            raise InvalidModelResponse("the claude CLI's output was not JSON") from exc
        if isinstance(data, list):  # some versions print every message, the result last
            results = [d for d in data if isinstance(d, dict) and d.get("type") == "result"]
            data = results[-1] if results else None
        if not isinstance(data, dict):
            raise InvalidModelResponse("the claude CLI's output was not a result object")

        text = data.get("result")
        if data.get("subtype") == "error_max_turns":
            raise self._used_a_tool("it needed more than one turn")
        denials = data.get("permission_denials")
        if isinstance(denials, list) and denials:
            raise self._used_a_tool(f"{len(denials)} denied tool request(s)")
        if result.returncode != 0 or data.get("is_error") is True:
            # A failure inside the run (not signed in, rate limited, ...) is
            # printed as the result.
            detail = text if isinstance(text, str) else str(data.get("subtype") or "")
            status = data.get("api_error_status")
            if isinstance(status, int) and not isinstance(status, bool):
                detail = f"{detail} (HTTP {status})"
            raise self._failure(detail, returncode=result.returncode)
        turns = data.get("num_turns")
        if isinstance(turns, int) and not isinstance(turns, bool) and turns > 1:
            raise self._used_a_tool(f"{turns} turns")
        if not isinstance(text, str):
            raise InvalidModelResponse("the claude CLI's result had no text")

        return CliOutput(text=text, usage=self._usage(data.get("usage")))

    @staticmethod
    def _usage(usage: object) -> Usage:
        if not isinstance(usage, dict):
            return Usage()
        # The API reports cached prompt tokens separately from input_tokens.
        # All three were sent to the model, so all three count as input.
        return _usage(
            _token_count(usage.get("input_tokens"))
            + _token_count(usage.get("cache_creation_input_tokens"))
            + _token_count(usage.get("cache_read_input_tokens")),
            _token_count(usage.get("output_tokens")),
        )


class CodexBackend(Backend):
    """Codex in non-interactive mode: ``codex exec --json -``."""

    name = "codex"
    executable = "codex"
    environment = ("CODEX_HOME",)
    install_hint = "install the Codex CLI and sign in by running `codex login` once"
    tool_isolation_gap = (
        "Codex documents switches for its command, image, web-search, multi-agent and connector "
        "tools, and the bridge sets them all, but none for its file-editing tool, and no real "
        "codex run has been inspected. The read-only sandbox is what stops writes"
    )

    # Event items that are not tool use. Anything else (command_execution,
    # file_change, mcp_tool_call, web_search, or a type this code has never
    # heard of) fails the call.
    _HARMLESS_ITEMS: ClassVar[frozenset[str]] = frozenset(
        {"agent_message", "reasoning", "todo_list", "error"}
    )

    def arguments(self, model: str | None) -> list[str]:
        arguments = [
            "exec",
            "--json",  # events as JSON Lines on stdout
            "--color",
            "never",
            "--sandbox",
            "read-only",  # the backstop: nothing the CLI runs may write
            "--skip-git-repo-check",  # the working directory is an empty temp dir
            "--ephemeral",  # no session files
            "--ignore-user-config",  # no user config.toml, so no MCP servers from it
            "--ignore-rules",
        ]
        for override in (
            "approval_policy=never",  # never wait for a human
            "features.shell_tool=false",  # no command execution tools
            "features.unified_exec=false",
            "features.view_image=false",
            "features.multi_agent=false",
            "features.apps=false",  # no connectors
            "features.hooks=false",
            "web_search=disabled",
            "project_doc_max_bytes=0",  # no AGENTS.md instructions
        ):
            arguments += ["-c", override]
        if model is not None:
            arguments += ["--model", model]
        arguments.append("-")  # read the whole prompt from stdin
        return arguments

    def interpret(self, result: ProcessResult) -> CliOutput:
        text: str | None = None
        usage = Usage()
        failure: str | None = None
        turn_failed = False
        saw_event = False
        for line in result.stdout.splitlines():
            try:
                event = strict_json_loads(line)
            except ValueError:
                continue  # not an event line
            if not isinstance(event, dict):
                continue
            saw_event = True
            kind = event.get("type")
            item = event.get("item")
            if isinstance(item, dict):
                item_type = item.get("type")
                if item_type not in self._HARMLESS_ITEMS:
                    raise self._used_a_tool(f"item type {item_type!r}")
                if kind == "item.completed" and item_type == "agent_message":
                    message = item.get("text")
                    text = message if isinstance(message, str) else text
            elif kind == "turn.completed":
                counts = event.get("usage")
                if isinstance(counts, dict):
                    usage = _usage(
                        _token_count(counts.get("input_tokens")),
                        _token_count(counts.get("output_tokens")),
                    )
            elif kind in ("turn.failed", "error"):
                # "error" also announces reconnect attempts that then succeed,
                # so only turn.failed (or a bad exit code) settles it.
                turn_failed = turn_failed or kind == "turn.failed"
                error = event.get("error")
                detail = error.get("message") if isinstance(error, dict) else event.get("message")
                failure = detail if isinstance(detail, str) else failure

        if turn_failed or result.returncode != 0:
            raise self._failure(failure or _stderr_text(result), returncode=result.returncode)
        if not saw_event:
            raise InvalidModelResponse("the codex CLI's output contained no JSON events")
        if text is None:
            raise InvalidModelResponse("the codex CLI's output contained no agent message")
        return CliOutput(text=text, usage=usage)


BACKENDS: dict[str, type[Backend]] = {
    ClaudeBackend.name: ClaudeBackend,
    CodexBackend.name: CodexBackend,
}
