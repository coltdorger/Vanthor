"""Where VANTHOR keeps a user's data when nothing says otherwise (ADR-0016).

The default is the platform's per-user data directory, never the current
directory: a database that appears in a project folder gets committed by
accident, and one in a shared folder is read by other people.

This is the logic of the ``platformdirs`` package for the one directory
VANTHOR needs, written out to avoid a dependency.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

APP_DIR_NAME = "vanthor"
DATABASE_FILE_NAME = "vanthor.db"
# The emergency stop file, next to the database (ADR-0018, slice 2).
STOP_FILE_NAME = "STOP"


def default_data_dir(
    environ: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    home: Path | None = None,
) -> Path:
    """The per-user data directory for this platform.

    * Windows: ``%LOCALAPPDATA%\\vanthor`` (local, not roaming: a database
      should not be synced between machines by the profile).
    * macOS: ``~/Library/Application Support/vanthor``.
    * Elsewhere: ``$XDG_DATA_HOME/vanthor``, or ``~/.local/share/vanthor``.

    The arguments exist so each platform's rule can be tested on any machine.
    """
    env = os.environ if environ is None else environ
    system = sys.platform if platform is None else platform
    home_dir = Path.home() if home is None else home
    if system == "win32":
        base = _absolute(env.get("LOCALAPPDATA")) or home_dir / "AppData" / "Local"
    elif system == "darwin":
        base = home_dir / "Library" / "Application Support"
    else:
        base = _absolute(env.get("XDG_DATA_HOME")) or home_dir / ".local" / "share"
    return base / APP_DIR_NAME


def _absolute(value: str | None) -> Path | None:
    # The XDG specification says a relative path here is invalid and must be
    # ignored. The same caution fits LOCALAPPDATA.
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else None
