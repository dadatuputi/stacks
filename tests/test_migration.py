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
    legacy = tmp_path / "home" / ".stacks"
    cfg = tmp_path / "home" / "cfg" / "stacks"
    cache = tmp_path / "home" / "cache" / "stacks"
    return legacy, cfg, cache


def _write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.chmod(path, mode)


def _old_home(legacy):
    """A ~/.stacks as an older stacks left it."""
    legacy.mkdir(parents=True, mode=0o700)
    _write(legacy / "auth-default.json", '{"token": 1}')
    _write(legacy / "auth-default.keyring", "")
    _write(legacy / "keyring-id", "0" * 32 + "\n")
    _write(legacy / "settings.json", '{"workers": 2}', 0o644)
    _write(legacy / "cache" / "library.json", '{"items": []}', 0o644)
    _write(legacy / "cache" / "profile-work" / "library.json", '{"items": [1]}', 0o644)
    _write(legacy / "cache" / "pdfs" / "B0.pdf", "%PDF", 0o644)


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_first_run_moves_config_and_cache_files(dirs):
    legacy, cfg, cache = dirs
    _old_home(legacy)

    assert config.home_dir() == cfg
    assert config.cache_dir() == cache
    assert (cfg / "auth-default.json").read_text() == '{"token": 1}'
    for name in ("auth-default.keyring", "keyring-id", "settings.json"):
        assert (cfg / name).is_file()
    assert (cache / "library.json").read_text() == '{"items": []}'
    assert (cache / "profile-work" / "library.json").is_file()
    assert (cache / "pdfs" / "B0.pdf").is_file()
    assert config.Settings.load().workers == 2

    # modes kept; both folders owner-only
    assert _mode(cfg / "auth-default.json") == 0o600
    assert _mode(cfg / "settings.json") == 0o644
    assert _mode(cfg) == 0o700 and _mode(cache) == 0o700

    # ~/.stacks keeps only the note saying where things went
    assert [p.name for p in legacy.iterdir()] == [config.MOVED_NOTE]
    note = (legacy / config.MOVED_NOTE).read_text()
    assert str(cfg) in note and str(cache) in note and f"STACKS_HOME={cfg}" in note
    assert f"library cache and PDFs in {cfg / 'cache'}" in note  # an older stacks' cache stays apart

    report = config.migrate()
    assert report is not None and report.error is None and not report.kept
    assert (legacy / "auth-default.json", cfg / "auth-default.json") in report.moved
    assert (legacy / "cache" / "pdfs" / "B0.pdf", cache / "pdfs" / "B0.pdf") in report.moved
    assert len(report.moved) == 7
    assert config.migrate() is None  # reported once


def test_existing_destination_file_is_never_overwritten(dirs):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    _write(cache / "library.json", "newer", 0o600)

    assert config.home_dir() == cfg
    assert (cache / "library.json").read_text() == "newer"
    assert (legacy / "cache" / "library.json").read_text() == '{"items": []}'  # left where it was
    assert (cfg / "auth-default.json").is_file()  # the rest moved
    report = config.migrate()
    assert report.error is None
    assert [(p, why) for p, why in report.kept] == [
        (legacy / "cache" / "library.json", f"{cache / 'library.json'} already exists")
    ]
    assert sorted(p.name for p in legacy.iterdir()) == [config.MOVED_NOTE, "cache"]


def test_a_failed_move_keeps_every_file_and_uses_the_old_folder(dirs, monkeypatch):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    real_place, calls = config._place, []

    def place(src, dest):
        calls.append(src)
        if len(calls) == 3:
            raise OSError(errno.EIO, "disk on fire")
        real_place(src, dest)

    monkeypatch.setattr(config, "_place", place)

    assert config.home_dir() == legacy
    assert config.cache_dir() == legacy / "cache"
    assert config.fell_back()
    assert (legacy / "auth-default.json").read_text() == '{"token": 1}'
    assert (legacy / "cache" / "pdfs" / "B0.pdf").is_file()
    assert not (legacy / config.MOVED_NOTE).exists()
    # the copies made before the failure are gone again
    assert not [p for p in cfg.rglob("*") if p.is_file()]
    assert not [p for p in cache.rglob("*") if p.is_file()]
    report = config.migrate()
    assert report.error and "disk on fire" in report.error and not report.moved


def test_across_filesystems_files_are_copied_with_their_modes(dirs, monkeypatch):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    real_link = os.link

    def link(src, dst, *a, **k):
        if not str(src).endswith(".stacks-move"):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(config.os, "link", link)

    assert config.home_dir() == cfg
    assert (cfg / "auth-default.json").read_text() == '{"token": 1}'
    assert _mode(cfg / "auth-default.json") == 0o600
    assert _mode(cache / "library.json") == 0o644
    assert not list(cfg.glob(".*stacks-move"))
    assert [p.name for p in legacy.iterdir()] == [config.MOVED_NOTE]


def test_stacks_home_bypasses_the_move(dirs, tmp_path, monkeypatch):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))

    assert config.home_dir() == tmp_path / "h"
    assert config.cache_dir() == tmp_path / "h" / "cache"
    assert config.migrate() is None
    assert (legacy / "auth-default.json").is_file() and not cfg.exists() and not cache.exists()


def test_no_move_when_the_new_folder_has_a_login(dirs):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    _write(cfg / "auth-default.json", "new")

    assert config.home_dir() == cfg
    assert config.migrate() is None
    assert (cfg / "auth-default.json").read_text() == "new"
    assert config.legacy_auth_files() == [legacy / "auth-default.json"]
    check = doctor.check_folders(cfg, config.cache_dir(), legacy, config.legacy_auth_files())
    assert check.status == "warn" and "auth-default.json" in check.detail
    assert f"STACKS_HOME={cfg}" in check.hint and str(cfg / "cache") in check.hint
    assert "older stacks" in check.hint and "interrupted" in check.hint  # both causes named


def test_doctor_shows_the_folders(tmp_path):
    ok = doctor.check_folders(tmp_path / "c", tmp_path / "k", tmp_path / ".stacks", [])
    assert ok.status == "ok" and str(tmp_path / "c") in ok.detail and str(tmp_path / "k") in ok.detail
    failed = doctor.check_folders(tmp_path / ".stacks", tmp_path / ".stacks" / "cache", tmp_path / ".stacks", [], True)
    assert failed.status == "warn" and "failed" in failed.hint


def test_cli_prints_what_moved_and_how_to_keep_an_older_stacks_working(dirs, monkeypatch, capsys):
    from stacks import cli

    legacy, cfg, _cache = dirs
    _old_home(legacy)
    monkeypatch.setattr(ui.console, "width", 1000)
    monkeypatch.setattr(sys, "argv", ["stacks", "auth", "status"])
    with pytest.raises(SystemExit):
        cli.main()
    out = capsys.readouterr().out
    assert f"{legacy / 'auth-default.json'} → {cfg / 'auth-default.json'}" in out
    assert "older stacks" in out and f"STACKS_HOME={cfg}" in out
    assert f"library cache and PDFs in {cfg / 'cache'}" in out


def test_cli_warns_when_the_move_fails(dirs, monkeypatch, capsys):
    from stacks import cli

    legacy, _cfg, _cache = dirs
    _old_home(legacy)
    monkeypatch.setattr(config, "_place", lambda s, d: (_ for _ in ()).throw(OSError(errno.EACCES, "denied")))
    monkeypatch.setattr(ui.console, "width", 1000)
    monkeypatch.setattr(sys, "argv", ["stacks", "auth", "status"])
    with pytest.raises(SystemExit):
        cli.main()
    out = capsys.readouterr().out
    assert "nothing was moved" in out and f"uses {legacy} for this run" in out


def test_tests_never_see_the_real_home_on_any_platform(tmp_path):
    # Windows' Path.home() reads USERPROFILE; HOME alone would leave the real one.
    assert os.environ["USERPROFILE"] == str(tmp_path / "home")
    assert config.legacy_home() == tmp_path / "home" / ".stacks"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_linked_stacks_folder_is_never_emptied(dirs, tmp_path):
    legacy, cfg, cache = dirs
    target = tmp_path / "Dropbox" / "stacks"
    _old_home(target)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.symlink_to(target, target_is_directory=True)
    before = sorted(p.relative_to(target) for p in target.rglob("*"))

    assert config.home_dir() == legacy
    assert config.cache_dir() == legacy / "cache"
    assert sorted(p.relative_to(target) for p in target.rglob("*")) == before
    assert not cfg.exists() and not cache.exists()
    report = config.migrate()
    assert report.error and "is a link" in report.error and str(target) in report.error and not report.moved


def test_legacy_logins_are_not_reported_with_stacks_home(dirs, tmp_path, monkeypatch):
    legacy, _cfg, _cache = dirs
    _old_home(legacy)
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    assert config.legacy_auth_files() == []


def test_the_menu_shows_the_report_after_clearing_the_screen(dirs, monkeypatch, capsys):
    from stacks import auth as auth_mod, cli, interactive

    legacy, cfg, _cache = dirs
    _old_home(legacy)
    monkeypatch.setattr(ui.console, "width", 1000)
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
    assert f"{legacy / 'auth-default.json'} → {cfg / 'auth-default.json'}" in after.split("<<BANNER>>", 1)[1]


def test_an_interrupt_puts_everything_back(dirs, monkeypatch):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    real_place, calls = config._place, []

    def place(src, dest):
        calls.append(src)
        if len(calls) == 3:
            raise KeyboardInterrupt
        real_place(src, dest)

    monkeypatch.setattr(config, "_place", place)
    with pytest.raises(KeyboardInterrupt):
        config.home_dir()
    assert not [p for p in cfg.rglob("*") if p.is_file()]
    assert not [p for p in cache.rglob("*") if p.is_file()]
    assert (legacy / "auth-default.json").is_file() and not (legacy / config.MOVED_NOTE).exists()


@pytest.mark.parametrize("cross_fs", [False, True])
@pytest.mark.parametrize("where", ["first placement", "before removing originals"])
def test_a_killed_move_is_finished_by_the_next_run(dirs, monkeypatch, where, cross_fs):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    if cross_fs:
        real_link = os.link

        def link(src, dst, *a, **k):
            if not str(src).endswith(".stacks-move"):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_link(src, dst, *a, **k)

        monkeypatch.setattr(config.os, "link", link)

    import pathlib

    real_unlink, real_os_unlink = pathlib.Path.unlink, os.unlink
    real_place, real_fsync, placed, fsyncs = config._place, config._fsync_dir, [], []

    def place(src, dest):
        if where == "first placement" and placed:
            raise KeyboardInterrupt
        real_place(src, dest)
        placed.append(dest)

    def fsync_dir(d):
        fsyncs.append(d)
        if len(fsyncs) > 1:  # the first is the journal's
            raise KeyboardInterrupt
        real_fsync(d)

    # A kill runs no cleanup: make every unlink a no-op while the move runs.
    monkeypatch.setattr(pathlib.Path, "unlink", lambda self, *a, **k: None)
    monkeypatch.setattr(config.os, "unlink", lambda *a, **k: None)
    monkeypatch.setattr(config, "_place", place)
    if where == "before removing originals":
        monkeypatch.setattr(config, "_fsync_dir", fsync_dir)
    with pytest.raises(KeyboardInterrupt):
        config.home_dir()
    monkeypatch.setattr(pathlib.Path, "unlink", real_unlink)
    monkeypatch.setattr(config.os, "unlink", real_os_unlink)
    monkeypatch.setattr(config, "_place", real_place)
    monkeypatch.setattr(config, "_fsync_dir", real_fsync)

    assert placed and (cfg / config.MOVE_JOURNAL).is_file()
    if where == "first placement":
        # logins and settings go last, so the first file placed is neither
        assert placed[0].name not in ("auth-default.json", "settings.json")
    else:
        assert (cfg / "auth-default.json").is_file() and (legacy / "auth-default.json").is_file()

    # the next run
    monkeypatch.setattr(config, "_resolved", {})
    monkeypatch.setattr(config, "_pending", [])
    for name in [p.name for p in cfg.glob(".*.stacks-move")]:
        (cfg / name).unlink()  # a kill's leftover temp files; harmless
    assert config.home_dir() == cfg
    report = config.migrate()
    assert report is not None and report.error is None and not report.kept
    assert len(report.moved) == 7
    assert [p.name for p in legacy.iterdir()] == [config.MOVED_NOTE]
    assert not (cfg / config.MOVE_JOURNAL).exists()
    assert (cfg / "auth-default.json").read_text() == '{"token": 1}'
    assert (cache / "pdfs" / "B0.pdf").read_text() == "%PDF"
    assert config.Settings.load().workers == 2


def test_a_planted_temp_name_is_never_written_through(dirs, monkeypatch):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    real_link = os.link

    def link(src, dst, *a, **k):
        if not str(src).endswith(".stacks-move"):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(config.os, "link", link)
    _write(cfg / ".auth-default.json.stacks-move", "someone else's", 0o600)

    assert config.home_dir() == cfg
    assert (cfg / ".auth-default.json.stacks-move").read_text() == "someone else's"
    assert (cfg / "auth-default.json").read_text() == '{"token": 1}'


def test_a_refused_config_folder_says_how_to_fix_it(dirs, monkeypatch, capsys):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    _write(cfg, "not a folder")
    monkeypatch.setattr(ui.console, "width", 1000)

    assert config.home_dir() == legacy
    ui.render_migration(config.migrate())
    out = capsys.readouterr().out
    assert f"{cfg} isn't a folder" in out and "move it out of the way" in out and "set STACKS_HOME" in out
