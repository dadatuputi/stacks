"""The move from ~/.stacks to the platformdirs config and cache folders.

conftest points HOME and platformdirs into tmp_path; these tests unset
STACKS_HOME so the platform layout is in use."""

import errno
import os
import stat
import sys
from pathlib import Path

import pytest
from conftest import needs_symlinks, posix_modes, posix_uids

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

    # ~/.stacks is back, with only the note saying where things went
    assert [p.name for p in legacy.iterdir()] == [config.MOVED_NOTE]
    note = (legacy / config.MOVED_NOTE).read_text()
    assert str(cfg) in note and str(cache) in note and f"STACKS_HOME={cfg}" in note
    # an older stacks' cache stays apart (on Windows it is the new cache)
    assert (f"library cache and PDFs in {cfg / 'cache'}" in note) is not config._WINDOWS

    report = config.migrate()
    assert report is not None and report.error is None and report.cache_moved and not report.warnings
    assert config.migrate() is None  # reported once
    assert config.fallback_reason() is None and config.legacy_auth_files() == []


@posix_modes
def test_the_move_keeps_file_modes_and_makes_the_folders_owner_only(dirs):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    assert config.home_dir() == cfg and config.cache_dir() == cache
    assert _mode(cfg / "auth-default.json") == 0o600
    assert _mode(cfg / "settings.json") == 0o644
    assert _mode(cfg) == 0o700 and _mode(cache) == 0o700
    assert _mode(legacy) == 0o700  # recreated for the note


def test_a_note_left_from_an_earlier_move_starts_no_new_one(dirs, monkeypatch):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    config.home_dir()
    monkeypatch.setattr(config, "_resolved", {})
    monkeypatch.setattr(config, "_pending", [])
    assert config.migrate() is None
    assert config.home_dir() == cfg


def test_a_config_folder_with_other_files_is_never_moved_onto(dirs):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    _write(cfg / "notes.txt", "mine")
    before = _tree(legacy)

    assert config.home_dir() == legacy
    assert config.cache_dir() == legacy / "cache"
    _assert_untouched(legacy, before)
    assert (cfg / "notes.txt").read_text() == "mine" and not cache.exists()
    report = config.migrate()
    assert "holds other files" in report.error and f"STACKS_HOME={legacy}" in report.error
    check = doctor.check_folders(legacy, legacy / "cache", legacy, [], config.fallback_reason())
    assert check.status == "warn" and "holds other files" in check.hint


def _forget_this_run(monkeypatch):
    """A new process: the migration is resolved again."""
    monkeypatch.setattr(config, "_resolved", {})
    monkeypatch.setattr(config, "_pending", [])


@pytest.mark.parametrize("name", ["settings.json", "auth-default.json"])
def test_config_an_older_stacks_writes_to_stacks_after_the_move_is_not_used(dirs, monkeypatch, capsys, name):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    assert config.home_dir() == cfg
    _write(legacy / name, '{"workers": 3}')
    before = _tree(legacy)
    _forget_this_run(monkeypatch)

    assert config.home_dir() == cfg
    assert config.cache_dir() == cache
    assert config.fallback_reason() is None
    assert config.Settings.load().workers == 2
    assert _tree(legacy) == before
    report = config.migrate()
    assert report.error is None and not report.moved
    assert f"{legacy} still holds {name}" in report.warnings[0] and f"it uses {cfg}" in report.warnings[0]
    assert "Deleting or moving that file" in report.warnings[0] and "stops this warning" in report.warnings[0]
    assert "`stacks doctor`" in report.warnings[0]
    ui.render_migration(report)
    out = capsys.readouterr().out
    assert f"still holds {name}" in out and "moved its files" not in out and "for this run" not in out
    assert config.legacy_auth_files() == ([legacy / name] if name.startswith("auth-") else [])


def test_a_config_folder_holding_a_login_is_used_and_stacks_left_alone(dirs):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    _write(cfg / "auth-default.json", "new")
    before = _tree(legacy)

    assert config.home_dir() == cfg
    _assert_untouched(legacy, before)
    assert (cfg / "auth-default.json").read_text() == "new"
    report = config.migrate()
    assert report.error is None and "still holds auth-default.json, settings.json" in report.warnings[0]
    # the shared advice, in the variant for a login still in ~/.stacks
    assert config.older_stacks_note(legacy, cfg, login_moved=False) in report.warnings[0]
    assert "won't find your login" not in report.warnings[0]
    check = doctor.check_folders(cfg, _cache, legacy, config.legacy_auth_files(), config.fallback_reason())
    assert check.status == "warn" and "still holds auth-default.json" in check.detail


def _moved_by_another_stacks(legacy, leave_note):
    """os.rename as seen by the loser of two first runs at once: the other
    stacks renames ~/.stacks first (and maybe leaves its note)."""
    real_rename = os.rename

    def rename(src, dst):
        if os.fspath(src) == os.fspath(legacy):
            real_rename(src, dst)
            if not leave_note:
                raise FileNotFoundError(errno.ENOENT, "No such file or directory")
            legacy.mkdir()
            (legacy / config.MOVED_NOTE).write_text("moved")
            raise OSError(errno.ENOTEMPTY, "Directory not empty")
        real_rename(src, dst)

    return rename


@pytest.mark.parametrize("leave_note", [False, True])
def test_a_move_made_by_another_stacks_at_the_same_moment_is_used(dirs, monkeypatch, leave_note):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    monkeypatch.setattr(config.os, "rename", _moved_by_another_stacks(legacy, leave_note))

    assert config.home_dir() == cfg
    assert config.fallback_reason() is None
    assert config.migrate() is None  # the other stacks reports its move
    assert (cfg / "auth-default.json").read_text() == '{"token": 1}'
    assert config.Settings.load().workers == 2


@needs_symlinks
@pytest.mark.parametrize("target", ["empty", "dangling"])
def test_a_link_with_no_login_behind_it_is_not_an_error(dirs, tmp_path, target):
    legacy, cfg, cache = dirs
    linked = tmp_path / "elsewhere"
    if target == "empty":
        linked.mkdir()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.symlink_to(linked, target_is_directory=True)

    assert config.migrate() is None
    assert config.fallback_reason() is None
    assert config.home_dir() == cfg and config.cache_dir() == cache
    assert legacy.is_symlink()


@posix_uids
def test_another_users_stacks_folder_is_named_and_never_offered(dirs, monkeypatch, capsys):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    before = _tree(legacy)
    me = os.getuid() + 1
    monkeypatch.setattr(config.os, "getuid", lambda: me)

    report = config.migrate()
    assert report.error is None and not report.moved and len(report.warnings) == 1
    assert f"belongs to another user (uid {os.stat(legacy).st_uid})" in report.warnings[0]
    assert config.legacy_auth_files() == [] and config.fallback_reason() is None
    _assert_untouched(legacy, before)
    assert not cfg.exists() and not cache.exists()
    ui.render_migration(report)
    assert "belongs to another user" in capsys.readouterr().out


@posix_uids
def test_an_empty_folder_of_another_user_is_not_mentioned(dirs, monkeypatch):
    legacy, _cfg, _cache = dirs
    legacy.mkdir(parents=True)
    me = os.getuid() + 1
    monkeypatch.setattr(config.os, "getuid", lambda: me)
    assert config.migrate() is None


def test_windows_removes_an_empty_config_folder_before_renaming(dirs, monkeypatch):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    cfg.mkdir(parents=True)
    real_rename = os.rename

    def windows_rename(src, dst):  # Windows' rename refuses any existing destination
        if os.path.lexists(dst):
            raise FileExistsError(errno.EEXIST, "Cannot create a file when that file already exists")
        real_rename(src, dst)

    monkeypatch.setattr(config, "_WINDOWS", True)
    monkeypatch.setattr(config.os, "rename", windows_rename)
    assert config.home_dir() == cfg
    assert config.migrate().moved


def test_a_cache_folder_inside_the_config_folder_windows_layout(dirs, monkeypatch):
    """On a case-insensitive disk (CI's Windows and macOS job) the moved
    <config>/cache already is <config>/Cache: nothing to rename. On Linux
    the two names differ and the cache is really renamed."""
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    import platformdirs

    monkeypatch.setattr(platformdirs, "user_cache_path", lambda *a, **k: cfg / "Cache")
    assert config.home_dir() == cfg
    assert config.cache_dir() == cfg / "Cache"
    assert (cfg / "Cache" / "pdfs" / "B0.pdf").is_file()
    report = config.migrate()
    assert report.error is None and report.cache_moved and not report.warnings


def test_an_empty_config_folder_is_moved_onto(dirs):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    cfg.mkdir(parents=True)
    assert config.home_dir() == cfg
    assert (cfg / "auth-default.json").is_file()


@needs_symlinks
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


@needs_symlinks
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
    assert "Nothing was moved" not in out and f"stacks is using {legacy} for this run" in out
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
    assert f"stayed in {cfg / 'cache'}" in out and "stacks library sync" in out and "can be deleted" in out
    # the old folder holds the PDFs too, which a library sync doesn't bring back
    assert "pdfs/" in out and "`stacks pdfs` again" in out, out

    # MOVED.txt says where the cache really is, not where it was meant to go
    note = (legacy / config.MOVED_NOTE).read_text()
    assert f"Library cache and PDFs: still in {cfg / 'cache'}, not moved to {cache}" in note
    assert f"Library cache and PDFs: {cache}\n" not in note

    # and doctor keeps saying so on later runs, after the one-time report
    _forget_this_run(monkeypatch)
    assert config.migrate() is None
    check = doctor.check_folders(cfg, cache, legacy, config.legacy_auth_files(), config.fallback_reason())
    assert check.status == "warn" and str(cfg / "cache") in check.detail
    assert "stacks library sync" in check.hint and "pdfs/" in check.hint and "can be deleted" in check.hint


def test_doctor_is_quiet_when_the_cache_folder_is_the_config_cache_folder(tmp_path):
    """STACKS_HOME and Windows keep the cache inside the config folder."""
    (tmp_path / "c" / "cache").mkdir(parents=True)
    check = doctor.check_folders(tmp_path / "c", tmp_path / "c" / "cache", tmp_path / ".stacks", [])
    assert check.status == "ok"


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
    # moving it in could replace the login already there
    assert "Move the login into" not in left.hint and "another profile name" in left.hint
    assert "--profile <name> auth import" in left.hint and "delete it" in left.hint
    # the login is still in ~/.stacks, where an older stacks does find it
    assert "won't find your login" not in left.hint


def test_doctor_reports_a_leftover_login_and_a_leftover_cache_together(tmp_path):
    cfg, legacy = tmp_path / "c", tmp_path / ".stacks"
    (cfg / "cache").mkdir(parents=True)
    check = doctor.check_folders(cfg, tmp_path / "k", legacy, [legacy / "auth-x.json"])
    assert check.status == "warn"
    assert "still holds auth-x.json" in check.detail and f"{cfg / 'cache'} is left from the move" in check.detail
    assert "another profile name" in check.hint and "stacks library sync" in check.hint
    # each joined hint starts a sentence
    assert ". If it is left from the move: `stacks library sync`" in check.hint


def test_doctor_allows_that_an_older_stacks_may_use_the_config_cache(tmp_path):
    """An older stacks run with STACKS_HOME=<config> keeps its cache in
    <config>/cache, so doctor must not call that folder a leftover to delete."""
    cfg = tmp_path / "c"
    (cfg / "cache").mkdir(parents=True)
    check = doctor.check_folders(cfg, tmp_path / "k", tmp_path / ".stacks", [])
    assert check.status == "warn"
    assert f"used by an older stacks run with STACKS_HOME={cfg}; delete it only if neither" in check.detail


def test_older_stacks_note_variants(tmp_path, monkeypatch):
    legacy, cfg = tmp_path / ".stacks", tmp_path / "c"
    monkeypatch.setattr(config, "_WINDOWS", False)
    moved = config.older_stacks_note(legacy, cfg)
    assert "won't find your login" in moved and f"STACKS_HOME={cfg}" in moved
    assert f"in {cfg / 'cache'}, separate from the new cache" in moved
    kept = config.older_stacks_note(legacy, cfg, login_moved=False)
    assert "won't find your login" not in kept and f"STACKS_HOME={cfg}" in kept
    # Windows' new cache folder is <config>\Cache, the old cache folder itself
    monkeypatch.setattr(config, "_WINDOWS", True)
    for note in (config.older_stacks_note(legacy, cfg), config.older_stacks_note(legacy, cfg, login_moved=False)):
        assert "separate from the new cache" not in note and "library cache" not in note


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
    assert (f"library cache and PDFs in {cfg / 'cache'}" in out) is not config._WINDOWS
    assert "won't find your login" in out and "won't find your login" in (legacy / config.MOVED_NOTE).read_text()


def test_a_move_of_settings_alone_does_not_say_the_login_moved(dirs, monkeypatch, capsys):
    from stacks import cli

    legacy, cfg, _cache = dirs
    _write(legacy / "settings.json", '{"workers": 2}', 0o644)
    monkeypatch.setattr(sys, "argv", ["stacks", "auth", "status"])
    with pytest.raises(SystemExit):
        cli.main()
    out = capsys.readouterr().out
    assert f"{legacy} → {cfg}" in out and f"STACKS_HOME={cfg}" in out
    assert "won't find your login" not in out
    assert "won't find your login" not in (legacy / config.MOVED_NOTE).read_text()


def test_the_report_skips_the_cache_line_when_the_old_cache_is_the_cache_folder(dirs, capsys):
    """On Windows <config>\\cache is the cache folder <config>\\Cache, so
    "cache → Cache" named one folder twice."""
    legacy, cfg, _cache = dirs
    (cfg / "cache").mkdir(parents=True)
    ui.render_migration(config.Migration(legacy, cfg, cfg / "cache", moved=True, cache_moved=True, login_moved=True))
    out = capsys.readouterr().out
    assert f"{legacy} → {cfg}" in out and "cache →" not in out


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
    assert f"stacks is using {legacy} for this run" in out and "set STACKS_HOME" in out


def test_a_test_that_undoes_the_isolation_fails(pytester, tmp_path, monkeypatch):
    # pytester gives the inner run its own HOME, outside each inner tmp_path
    pytester.makeconftest((Path(__file__).parent / "conftest.py").read_text())
    pytester.makepyfile(
        """
        def test_undoes(monkeypatch):
            monkeypatch.undo()

        def test_scoped(monkeypatch):
            with monkeypatch.context() as m:
                m.setenv("X", "1")
        """
    )
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=2, errors=1)
    result.stdout.fnmatch_lines(
        ["*ERROR at teardown of test_undoes*", "this test reached outside tmp_path: Path.home()*"]
    )
    # pytester pointed this test's HOME at its own folder; put conftest's back
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(tmp_path / "home"))


def test_the_loser_of_a_race_does_not_warn_about_a_folder_already_moved(dirs, monkeypatch):
    legacy, cfg, _cache = dirs
    _old_home(legacy)
    real_overlaps = config._overlaps

    def overlaps(a, b):
        # the other stacks moves ~/.stacks between this one's listing and its own move
        if legacy.is_dir() and not (legacy / config.MOVED_NOTE).exists():
            cfg.parent.mkdir(parents=True, exist_ok=True)
            os.rename(legacy, cfg)
            legacy.mkdir()
            (legacy / config.MOVED_NOTE).write_text("moved")
        return real_overlaps(a, b)

    monkeypatch.setattr(config, "_overlaps", overlaps)
    assert config.home_dir() == cfg
    assert config.migrate() is None  # the other stacks reports its move
    assert config.fallback_reason() is None


@needs_symlinks
@pytest.mark.parametrize("target", ["empty", "dangling"])
def test_a_config_folder_that_is_a_link_is_never_moved_onto(dirs, tmp_path, target):
    legacy, cfg, cache = dirs
    _old_home(legacy)
    elsewhere = tmp_path / "synced" / "stacks"
    if target == "empty":
        elsewhere.mkdir(parents=True)
    cfg.parent.mkdir(parents=True)
    cfg.symlink_to(elsewhere, target_is_directory=True)
    before = _tree(legacy)

    assert config.home_dir() == legacy
    _assert_untouched(legacy, before)
    assert cfg.is_symlink() and not cache.exists()
    error = config.migrate().error
    assert f"{cfg} is a link" in error and f"STACKS_HOME={legacy}" in error
