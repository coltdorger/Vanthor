"""The policy of a ``vanthor chat`` turn (ADR-0024, section 14.8).

A wrapper round the workspace's policy. Every tool is decided by the
workspace's policy as in ``vanthor run``, except the assistant's own
(``remember`` and ``hand_off``), which get one answer whatever is stored:
**ask a person, this time**. A stored rule can't make one of them run
without a question, because there is no path here that returns "allow" for
them. ``denied`` (``--deny-tool``) takes a tool away for a conversation:
any tool, the assistant's own, a built-in one or a plugin's, and before
anything else is asked (decision 96).

Why they need no stored rule of their own: they exist only in a command a
person typed and stays in front of, and each call is a question to that
person. The allow list of ``hand_off`` (``vanthor chat allow``) is the
stored, audited opt-in, and it is empty by default (decision 87).
"""

from __future__ import annotations

from collections.abc import Iterable

from vanthor.security.policy import Decision, PermissionPolicy, PolicyDecision, PolicyRequest


class AssistantPolicy:
    def __init__(
        self,
        inner: PermissionPolicy,
        *,
        asking: Iterable[str],
        user_id: str,
        workspace_id: str,
        denied: Iterable[str] = (),
    ) -> None:
        self._inner = inner
        self._asking = frozenset(asking)
        self._denied = frozenset(denied)
        self._user_id = user_id
        self._workspace_id = workspace_id

    def evaluate(self, request: PolicyRequest) -> PolicyDecision:
        name = request.tool.name
        if name in self._denied:
            return PolicyDecision(Decision.DENY, f"tool {name!r} is denied for this conversation")
        if name not in self._asking or request.tool.plugin is not None:
            return self._inner.evaluate(request)
        if (request.user_id, request.workspace_id) != (self._user_id, self._workspace_id):
            return PolicyDecision(Decision.DENY, "this policy belongs to another workspace")
        return PolicyDecision(Decision.REQUIRE_APPROVAL, f"tool {name!r} asks a person every time")
