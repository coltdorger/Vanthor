"""Plugins: independently developed tools, enabled per workspace (ADR-0018).

A plugin author needs two names from VANTHOR: :class:`PluginSetup`, which
``register`` is given, and :class:`vanthor.tools.Tool`, which it returns.
"""

from vanthor.plugins.loader import (
    ENTRY_POINT_GROUP,
    Discovery,
    PluginCandidate,
    PluginSetup,
    code_digest,
    discover,
    inspect_module,
    load,
    prefix_conflict,
)
from vanthor.plugins.manifest import (
    CAPABILITIES,
    MANIFEST_FILE_NAME,
    ConfigField,
    ManifestSecret,
    ManifestTool,
    PluginManifest,
    parse_manifest,
    tool_prefix,
)

__all__ = [
    "CAPABILITIES",
    "ENTRY_POINT_GROUP",
    "MANIFEST_FILE_NAME",
    "ConfigField",
    "Discovery",
    "ManifestSecret",
    "ManifestTool",
    "PluginCandidate",
    "PluginManifest",
    "PluginSetup",
    "code_digest",
    "discover",
    "inspect_module",
    "load",
    "parse_manifest",
    "prefix_conflict",
    "tool_prefix",
]
