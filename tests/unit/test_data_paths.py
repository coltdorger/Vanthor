"""Where the session database goes by default, per platform (ADR-0016 section 8)."""

from __future__ import annotations

from pathlib import Path

import pytest

from vanthor.config.paths import default_data_dir
from vanthor.config.settings import Settings
from vanthor.core.errors import ConfigurationError
from vanthor.memory import Scope

# Absolute on every platform: on Windows a path needs a drive to be absolute.
HOME = Path(Path.cwd().anchor) / "home" / "someone"


def test_linux_uses_xdg_data_home_or_the_xdg_default(tmp_path):
    assert default_data_dir({}, platform="linux", home=HOME) == HOME / ".local/share/vanthor"
    xdg = tmp_path / "xdg"
    assert (
        default_data_dir({"XDG_DATA_HOME": str(xdg)}, platform="linux", home=HOME)
        == xdg / "vanthor"
    )


def test_a_relative_or_empty_xdg_data_home_is_ignored():
    for value in ("relative/dir", ""):
        found = default_data_dir({"XDG_DATA_HOME": value}, platform="linux", home=HOME)
        assert found == HOME / ".local/share/vanthor"


def test_macos_uses_application_support():
    found = default_data_dir({"XDG_DATA_HOME": str(HOME / "ignored")}, platform="darwin", home=HOME)
    assert found == HOME / "Library/Application Support/vanthor"


def test_windows_uses_local_app_data(tmp_path):
    local = tmp_path / "AppData" / "Local"
    found = default_data_dir({"LOCALAPPDATA": str(local)}, platform="win32", home=HOME)
    assert found == local / "vanthor"
    assert default_data_dir({}, platform="win32", home=HOME) == HOME / "AppData/Local/vanthor"


def test_the_default_is_never_the_current_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for platform in ("linux", "darwin", "win32"):
        found = default_data_dir({}, platform=platform, home=HOME)
        assert tmp_path not in found.parents and found.is_absolute()


def test_the_real_platform_gives_an_absolute_per_user_directory():
    found = default_data_dir()
    assert found.is_absolute() and found.name == "vanthor"


# ---------------------------------------------------------------- settings
def test_session_settings_defaults():
    settings = Settings.from_env({})
    assert settings.persist_sessions is False  # nothing is stored unless asked
    assert settings.scope() == Scope(user_id="local", workspace_id="personal")
    assert (settings.data_dir, settings.db_path) == (None, None)
    budget = settings.context_budget()
    assert (budget.max_messages, budget.max_chars) == (200, 200_000)


def test_the_database_path_default_is_in_the_per_user_directory(tmp_path):
    env = {"XDG_DATA_HOME": str(tmp_path), "LOCALAPPDATA": str(tmp_path)}
    path = Settings.from_env({}).database_path(env)
    assert path.name == "vanthor.db" and path.parent.name == "vanthor" and path.is_absolute()


def test_data_dir_and_db_path_override_the_default(tmp_path):
    in_dir = Settings.from_env({"VANTHOR_DATA_DIR": str(tmp_path / "d")})
    assert in_dir.database_path() == tmp_path / "d" / "vanthor.db"
    exact = Settings.from_env(
        {"VANTHOR_DATA_DIR": str(tmp_path / "d"), "VANTHOR_DB_PATH": str(tmp_path / "x.sqlite")}
    )
    assert exact.database_path() == tmp_path / "x.sqlite"  # the more specific one wins


def test_a_relative_database_path_becomes_absolute(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    path = Settings.from_env({"VANTHOR_DB_PATH": "rel/v.db"}).database_path()
    assert path.is_absolute() and path == Path.cwd() / "rel" / "v.db"


def test_resolving_the_path_creates_nothing(tmp_path):
    Settings.from_env({"VANTHOR_DATA_DIR": str(tmp_path / "d")}).database_path()
    assert list(tmp_path.iterdir()) == []


def test_session_settings_from_the_environment():
    settings = Settings.from_env(
        {
            "VANTHOR_USER_ID": "colt",
            "VANTHOR_WORKSPACE_ID": "vanthor-dev",
            "VANTHOR_PERSIST_SESSIONS": "true",
            "VANTHOR_MAX_CONTEXT_MESSAGES": "40",
            "VANTHOR_MAX_CONTEXT_CHARS": "8000",
        }
    )
    assert settings.persist_sessions is True
    assert str(settings.scope()) == "user=colt, workspace=vanthor-dev"
    assert settings.context_budget().model_dump() == {
        "max_messages": 40,
        "max_chars": 8000,
        "max_knowledge_chars": 8000,  # the default (ADR-0017)
    }


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("VANTHOR_USER_ID", "../other"),
        ("VANTHOR_USER_ID", "has space"),
        ("VANTHOR_WORKSPACE_ID", "a/b"),
        ("VANTHOR_WORKSPACE_ID", "x" * 65),
        ("VANTHOR_PERSIST_SESSIONS", "maybe"),
        ("VANTHOR_MAX_CONTEXT_MESSAGES", "0"),
        ("VANTHOR_MAX_CONTEXT_CHARS", "-1"),
    ],
)
def test_bad_session_settings_fail_at_startup(variable, value):
    with pytest.raises(ConfigurationError, match=variable):
        Settings.from_env({variable: value})
