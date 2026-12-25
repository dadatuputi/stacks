"""Tests for config.py: the stacks home, profiles and settings."""

import os
import stat

import pytest
from conftest import posix_modes

from stacks import catalog, config, ui


def test_profiles_have_separate_library_caches(home):
    config.set_profile("default")
    default_cache = config.library_cache_file()
    assert default_cache == home / "cache" / "library.json"  # unchanged location
    default_cache.write_text('{"items": [{"asin": "B00000000A"}]}')

    config.set_profile("spouse")
    assert config.library_cache_file() != default_cache
    assert catalog.load_cached_items() == []
    config.library_cache_file().write_text('{"items": [{"asin": "B00000000B"}]}')

    config.set_profile("default")
    assert [i["asin"] for i in catalog.load_cached_items()] == ["B00000000A"]


@pytest.mark.parametrize("bad", ["a/../../x", "../up", "x\\y", "", ".hidden", "a b"])
def test_profile_names_cannot_escape_the_home(bad, home):
    if bad == "":
        config.set_profile(bad)  # empty means default
        assert config.library_cache_file() == home / "cache" / "library.json"
        return
    with pytest.raises(ValueError):
        config.set_profile(bad)


def test_invalid_profile_with_an_old_auth_file_says_what_to_rename(home):
    (config.home_dir() / "auth-my account.json").write_text("{}")
    with pytest.raises(ValueError) as ei:
        config.set_profile("my account")
    assert "rename" in str(ei.value) and "auth-my account.json" in str(ei.value)


def test_invalid_profile_without_a_file_has_no_rename_hint(home):
    with pytest.raises(ValueError) as ei:
        config.set_profile("my account")
    assert "rename" not in str(ei.value)


def test_invalid_profile_too_long_for_a_filename_is_still_a_valueerror(home):
    with pytest.raises(ValueError):
        config.set_profile("a b" * 200)


@posix_modes
def test_home_dir_is_owner_only(home):
    config.home_dir()
    assert stat.S_IMODE(os.stat(home).st_mode) == 0o700


@posix_modes
def test_existing_platform_config_dir_is_tightened(tmp_path, monkeypatch):
    # e.g. made by hand, or by another tool, with the umask's mode
    monkeypatch.delenv("STACKS_HOME", raising=False)
    home = tmp_path / "home" / "cfg" / "stacks"  # conftest's platformdirs stand-in
    home.mkdir(parents=True, mode=0o755)
    os.chmod(home, 0o755)
    assert config.home_dir() == home
    assert stat.S_IMODE(os.stat(home).st_mode) == 0o700


def test_unknown_quality_in_settings_falls_back():
    config.settings_file().write_text('{"quality": "ultra", "workers": 2}')
    with ui.console.capture() as cap:
        s = config.Settings.load()
    assert s.quality == "high" and s.workers == 2
    assert cap.get() == ""  # load() reports, the caller prints
    assert len(s.warnings) == 1 and "unknown quality 'ultra'" in s.warnings[0]


def test_default_download_dir_follows_the_home_folder_at_load_time(tmp_path, monkeypatch):
    # Read when Settings is made, not frozen at import: the import-time value
    # pointed every test run at the real ~/Audiobooks.
    # Path.home() reads HOME on POSIX and USERPROFILE on Windows
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path / "one"))
    assert config.Settings().download_dir == str(tmp_path / "one" / "Audiobooks")
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path / "two"))
    assert config.Settings.load().download_dir == str(tmp_path / "two" / "Audiobooks")


def test_too_many_workers_in_settings_is_capped():
    config.settings_file().write_text('{"workers": 400}')
    s = config.Settings.load()
    assert s.workers == config.MAX_WORKERS
    assert len(s.warnings) == 1 and "at most" in s.warnings[0]
