"""Context engine: decides what the model sees."""

from vanthor.context.budget import ContextBudget, fit_to_budget
from vanthor.context.builder import (
    DEFAULT_SYSTEM_PROMPT,
    REFERENCE_MARKER,
    ContextBuilder,
    render_reference,
)

__all__ = [
    "DEFAULT_SYSTEM_PROMPT",
    "REFERENCE_MARKER",
    "ContextBudget",
    "ContextBuilder",
    "fit_to_budget",
    "render_reference",
]
