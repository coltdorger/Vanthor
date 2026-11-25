"""Context engine: decides what the model sees."""

from vanthor.context.budget import ContextBudget, fit_to_budget
from vanthor.context.builder import DEFAULT_SYSTEM_PROMPT, ContextBuilder

__all__ = ["DEFAULT_SYSTEM_PROMPT", "ContextBudget", "ContextBuilder", "fit_to_budget"]
