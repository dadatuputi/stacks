"""The move from ~/.stacks to the platformdirs config and cache folders.

conftest points HOME and platformdirs into tmp_path; these tests unset
STACKS_HOME so the platform layout is in use."""

import errno
import os
import stat
import sys

import pytest

from stacks import config, doctor, ui


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.delenv("STACKS_HOME", raising=False)
    monkeypatch.setattr(ui.console, "width", 1000)
    legacy = tmp_path / "home" / ".stacks"
    cfg = tmp_path / "home" / "cfg" / "stacks"
    cache = tmp_path / "home" / "cache" / "stacks"
    return legacy, cfg, cache


def _write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.chmod(path, mode)


def _old_home(legacy, mode=0o755):
    """A ~/.stacks as an older stacks left it (made with the umask's mode)."""
    legacy.mkdir(parents=True)
    os.chmod(legacy, mode)
    _write(legacy / "auth-default.json", '{"token": 1}')
    _write(legacy / "auth-default.keyring", "")
    _write(legacy / "keyring-id", "0" * 32 + "\n")
    _write(legacy / "settings.json", '{"workers": 2}', 0o644)
    _write(legacy / "cache" / "library.json", '{"items": []}', 0o644)
    _write(legacy / "cache" / "profile-work" / "library.json", '{"items": [1]}', 0o644)
    _write(legacy / "cache" / "pdfs" / "B0.pdf", "%PDF", 0o644)


def _tree(root):
    return sorted((str(p.relative_to(root)), p.read_text() if p.is_file() else None) for p in root.rglob("*"))


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def _assert_untouched(legacy, before):
    assert _tree(legacy) == before
    assert not (legacy / config.MOVED_NOTE).exists()


def test_first_run_moves_the_folder_and_its_cache(dirs):
    legacy, cfg, cache = dirs
    _old_home(legacy)

    assert config.home_dir() == cfg
    assert config.cache_dir() == cache
    assert (cfg / "auth-default.json").read_text() == '{"token": 1}'
    for name in ("auth-default.keyring", "keyring-id", "settings.json"):
        assert (cfg / name).is_file()
    assert not (cfg / "cache").exists()
    assert (cache / "library.json").read_text() == '{"items": []}'
    assert (cache / "profile-work" / "library.json").is_file()
    assert (cache / "pdfs" / "B0.pdf").is_file()
    assert config.Settings.load().workers == 2

    # file modes kept; both folders owner-only
    assert _mode(cfg / "auth-default.json") == 0o600
    assert _mode(cfg / "settings.json") == 0o644
    assert _mode(cfg) == 0o700 and _mode(cache) == 0o700

    # ~/.stacks is back, owner-only, with only the note saying where things went
    assert [p.name for p in legacy.iterdir()] == [config.MOVED_NOTE]
    assert _mode(legacy) == 0o700
    note = (legacy / config.MOVED_NOTE).read_text()
    assert str(cfg) in note and str(cache) in note and f"STACKS_HOME={cfg}" in note
    assert f"library cache and PDFs in {cfg / 'cache'}" in note  # an older stacks' cache stays apart

    report = config.migrate()
    assert report is not None and report.error is None and report.cache_moved and not report.warnings
    assert config.migrate() is None  # reported once
    assert config.fallback_reason() is None and config.legacy_auth_files() == []


def test_a_note_left_from_an_earlier_move_starts_no_new_one(dirs, monkeypatch):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    config.home_dir()
    monkeypatch.setattr(config, "_resolved", {})
    monkeypatch.setattr(config, "_pending", [])
    assert config.migrate() is None
    assert config.home_dir() == cfg


def test_a_config_folder_with_files_is_never_moved_onto(dirs):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    _write(cfg / "auth-default.json", "new")
    before = _tree(legacy)

    assert config.home_dir() == legacy
    assert config.cache_dir() == legacy / "cache"
    _assert_untouched(legacy, before)
    assert (cfg / "auth-default.json").read_text() == "new" and not cache.exists()
    report = config.migrate()
    assert "isn't an empty folder" in report.error and "decide which to keep" in report.error
    check = doctor.check_folders(legacy, legacy / "cache", legacy, [], config.fallback_reason())
    assert check.status == "warn" and "decide which to keep" in check.hint


def test_an_empty_config_folder_is_moved_onto(dirs):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    cfg.mkdir(parents=True)
    assert config.home_dir() == cfg
    assert (cfg / "auth-default.json").is_file()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_linked_stacks_folder_is_never_moved(dirs, tmp_path):
    legacy, cfg, cache = dirs
    target = tmp_path / "Dropbox" / "stacks"
    _old_home(target)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.symlink_to(target, target_is_directory=True)
    before = _tree(target)

    assert config.home_dir() == legacy
    assert config.cache_dir() == legacy / "cache"
    assert _tree(target) == before and legacy.is_symlink()
    assert not cfg.exists() and not cache.exists()
    report = config.migrate()
    assert "is a link" in report.error and f"STACKS_HOME={target}" in report.error


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("which", ["config", "cache"])
@pytest.mark.parametrize("into", [".", "cache"])
def test_a_new_folder_linked_into_stacks_moves_and_deletes_nothing(dirs, which, into):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    link = cfg if which == "config" else cache
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(legacy / into, target_is_directory=True)
    before = _tree(legacy)

    assert config.home_dir() == legacy
    assert config.cache_dir() == legacy / "cache"
    _assert_untouched(legacy, before)
    assert config.Settings.load().workers == 2
    assert "inside it" in config.migrate().error


def test_a_failed_rename_moves_nothing_and_uses_the_old_folder(dirs, monkeypatch, capsys):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    before = _tree(legacy)

    def rename(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(config.os, "rename", rename)

    assert config.home_dir() == legacy
    assert config.cache_dir() == legacy / "cache"
    _assert_untouched(legacy, before)
    assert not cfg.exists() and not cache.exists()
    report = config.migrate()
    assert "Invalid cross-device link" in report.error
    assert f"Move it to {cfg} yourself" in report.error and f"STACKS_HOME={legacy}" in report.error
    ui.render_migration(report)
    out = capsys.readouterr().out
    assert "Nothing was moved" in out and f"uses {legacy} for this run" in out
    check = doctor.check_folders(legacy, legacy / "cache", legacy, [], config.fallback_reason())
    assert check.status == "warn" and "cross-device" in check.hint


def test_a_failed_cache_rename_still_moves_the_login(dirs, monkeypatch, capsys):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    real_rename = os.rename

    def rename(src, dst):
        if os.fspath(dst) == os.fspath(cache):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_rename(src, dst)

    monkeypatch.setattr(config.os, "rename", rename)

    assert config.home_dir() == cfg
    assert (cfg / "auth-default.json").is_file()
    assert (cfg / "cache" / "pdfs" / "B0.pdf").is_file()  # left where the first rename put it
    assert not cache.exists()
    assert [p.name for p in legacy.iterdir()] == [config.MOVED_NOTE]
    report = config.migrate()
    assert report.error is None and not report.cache_moved
    ui.render_migration(report)
    out = capsys.readouterr().out
    assert f"stayed in {cfg / 'cache'}" in out and "stacks library sync" in out and "can then be deleted" in out


def test_a_cache_folder_with_files_is_not_moved_onto(dirs):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    _write(cache / "library.json", "newer")

    assert config.home_dir() == cfg
    assert (cache / "library.json").read_text() == "newer"
    assert (cfg / "cache" / "library.json").read_text() == '{"items": []}'
    assert "already holds files" in config.migrate().warnings[0]


def test_a_failed_note_still_counts_as_moved(dirs, monkeypatch):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    real_mkdir = config.Path.mkdir

    def mkdir(self, *a, **k):
        if self == legacy:
            raise OSError(errno.EACCES, "Permission denied")
        return real_mkdir(self, *a, **k)

    monkeypatch.setattr(config.Path, "mkdir", mkdir)
    assert config.home_dir() == cfg
    report = config.migrate()
    assert report.error is None and config.MOVED_NOTE in report.warnings[0]


def test_stacks_home_bypasses_the_move(dirs, tmp_path, monkeypatch):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))

    assert config.home_dir() == tmp_path / "h"
    assert config.cache_dir() == tmp_path / "h" / "cache"
    assert config.migrate() is None
    assert config.legacy_auth_files() == [] and config.fallback_reason() is None
    assert (legacy / "auth-default.json").is_file() and not cfg.exists() and not cache.exists()


def test_doctor_shows_the_folders(tmp_path):
    ok = doctor.check_folders(tmp_path / "c", tmp_path / "k", tmp_path / ".stacks", [])
    assert ok.status == "ok" and str(tmp_path / "c") in ok.detail and str(tmp_path / "k") in ok.detail
    left = doctor.check_folders(tmp_path / "c", tmp_path / "k", tmp_path / ".stacks", [tmp_path / "auth-x.json"])
    assert left.status == "warn" and "auth-x.json" in left.detail
    assert "older stacks" in left.hint and f"STACKS_HOME={tmp_path / 'c'}" in left.hint


def test_cli_prints_what_moved_and_how_to_keep_an_older_stacks_working(dirs, monkeypatch, capsys):
    from stacks import cli

    legacy, cfg, cache = dirs
    _old_home(legacy)
    monkeypatch.setattr(sys, "argv", ["stacks", "auth", "status"])
    with pytest.raises(SystemExit):
        cli.main()
    out = capsys.readouterr().out
    assert f"{legacy} → {cfg}" in out and f"{cfg / 'cache'} → {cache}" in out
    assert "older stacks" in out and f"STACKS_HOME={cfg}" in out
    assert f"library cache and PDFs in {cfg / 'cache'}" in out


def test_tests_never_see_the_real_home_on_any_platform(tmp_path):
    # Windows' Path.home() reads USERPROFILE; HOME alone would leave the real one.
    assert os.environ["USERPROFILE"] == str(tmp_path / "home")
    assert config.legacy_home() == tmp_path / "home" / ".stacks"


def test_the_menu_shows_the_report_after_clearing_the_screen(dirs, monkeypatch, capsys):
    from stacks import auth as auth_mod, cli, interactive

    legacy, cfg, _cache = dirs
    _old_home(legacy)
    monkeypatch.setattr(ui.console, "clear", lambda *a, **k: print("<<CLEAR>>"))
    monkeypatch.setattr(interactive, "banner", lambda: print("<<BANNER>>"))
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": False, "path": "x"})
    monkeypatch.setattr(interactive, "_select", lambda *a, **k: "skip")
    monkeypatch.setattr(interactive, "_key_select", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["stacks"])
    with pytest.raises(SystemExit):
        cli.main()
    out = capsys.readouterr().out
    after = out.rsplit("<<CLEAR>>", 1)[-1]
    assert "<<BANNER>>" in after
    assert f"{legacy} → {cfg}" in after.split("<<BANNER>>", 1)[1]


def test_a_config_path_that_is_a_file_is_refused(dirs, capsys):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    _write(cfg, "not a folder")

    assert config.home_dir() == legacy
    assert cfg.read_text() == "not a folder"
    ui.render_migration(config.migrate())
    out = capsys.readouterr().out
    assert "Nothing was moved" in out and "set STACKS_HOME" in out
