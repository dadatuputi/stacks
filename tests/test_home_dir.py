import os
import stat
import sys

import pytest
from conftest import posix_modes, posix_uids

from stacks import config


@posix_modes
def test_new_override_is_created_owner_only(tmp_path, monkeypatch):
    home = tmp_path / "a" / "b"
    monkeypatch.setenv("STACKS_HOME", str(home))
    assert config.home_dir() == home
    assert stat.S_IMODE(os.stat(home).st_mode) == 0o700


@posix_modes
def test_existing_override_is_not_chmodded(tmp_path, monkeypatch):
    # e.g. STACKS_HOME pointed at a shared or synced folder: not ours to change
    home = tmp_path / "mine"
    home.mkdir()
    os.chmod(home, 0o750)
    monkeypatch.setenv("STACKS_HOME", str(home))
    config.home_dir()
    assert stat.S_IMODE(os.stat(home).st_mode) == 0o750


@posix_modes
def test_existing_cache_inside_the_override_is_not_chmodded(tmp_path, monkeypatch):
    home = tmp_path / "mine"
    (home / "cache").mkdir(parents=True)
    os.chmod(home / "cache", 0o750)
    monkeypatch.setenv("STACKS_HOME", str(home))
    assert config.cache_dir() == home / "cache"
    assert stat.S_IMODE(os.stat(home / "cache").st_mode) == 0o750


@posix_modes
def test_new_cache_inside_the_override_is_created_owner_only(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "mine"))
    assert stat.S_IMODE(os.stat(config.cache_dir()).st_mode) == 0o700


def test_override_that_is_a_file_is_refused(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_text("x")
    monkeypatch.setenv("STACKS_HOME", str(f))
    with pytest.raises(config.HomeDirError, match="isn't a folder"):
        config.home_dir()


@posix_uids
def test_home_owned_by_another_user_is_refused(tmp_path, monkeypatch):
    home = tmp_path / "theirs"
    home.mkdir()
    monkeypatch.setenv("STACKS_HOME", str(home))
    monkeypatch.setattr(config.os, "getuid", lambda: os.stat(home).st_uid + 1)
    with pytest.raises(config.HomeDirError, match="another user") as e:
        config.home_dir()
    assert "chown" in str(e.value) and "set STACKS_HOME" in str(e.value)  # both ways out


def test_cli_reports_home_dir_error_cleanly(tmp_path, monkeypatch, capsys):
    from stacks import cli

    f = tmp_path / "f"
    f.write_text("x")
    monkeypatch.setenv("STACKS_HOME", str(f))
    monkeypatch.setattr(sys, "argv", ["stacks", "auth", "status"])
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert ei.value.code == 1
    out = capsys.readouterr()
    assert "isn't a folder" in " ".join((out.out + out.err).split())


def test_legacy_activation_bytes_files_are_removed(tmp_path, monkeypatch):
    root = tmp_path / "h"
    root.mkdir(mode=0o700)
    for name in ("activation_bytes", "activation_bytes-work"):
        (root / name).write_text("deadbeef")
    (root / "activation_bytes-dir").mkdir()  # not a file stacks wrote: left alone
    (root / "auth-default.json").write_text("{}")  # unrelated files are untouched
    monkeypatch.setenv("STACKS_HOME", str(root))
    assert config.home_dir() == root
    assert sorted(p.name for p in root.iterdir()) == ["activation_bytes-dir", "auth-default.json"]
