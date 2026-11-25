"""Built-in safe demonstration tools."""

from vanthor.tools.builtin.calculator import calculator_tool
from vanthor.tools.registry import ToolRegistry


def builtin_registry() -> ToolRegistry:
    """A registry containing all built-in tools.

    Registering a tool does not authorize it. Permission policy decides that.
    """
    return ToolRegistry([calculator_tool])


__all__ = ["builtin_registry", "calculator_tool"]
