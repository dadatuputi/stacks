import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4, MP4Cover

from stacks import auth as auth_mod, catalog, cli, config, tagger


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    yield tmp_path / "h"
    config.set_profile("default")


def test_profiles_have_separate_library_caches(home):
    config.set_profile("default")
    default_cache = config.library_cache_file()
    assert default_cache == home / "cache" / "library.json"  # unchanged location
    default_cache.write_text('{"items": [{"asin": "A1"}]}')

    config.set_profile("spouse")
    assert config.library_cache_file() != default_cache
    assert config.chapters_cache_file().parent == config.library_cache_file().parent
    assert catalog.load_cached_items() == []
    config.library_cache_file().write_text('{"items": [{"asin": "B1"}]}')

    config.set_profile("default")
    assert [i["asin"] for i in catalog.load_cached_items()] == ["A1"]


def test_cli_profile_option_selects_the_cache(home, monkeypatch):
    from typer.testing import CliRunner

    seen = {}
    monkeypatch.setattr(
        catalog, "load_cached_items", lambda: seen.setdefault("path", config.library_cache_file()) and []
    )
    CliRunner().invoke(cli.app, ["--profile", "spouse", "library", "list"])
    assert "profile-spouse" in str(seen["path"])


def test_tracebacks_do_not_show_locals():
    assert cli.app.pretty_exceptions_show_locals is False


def test_wrong_import_password_is_a_clean_autherror(home, tmp_path, monkeypatch):
    src = tmp_path / "auth.txt"
    src.write_text("{}")

    def from_file(cls, path, password=None):
        raise ValueError(f"decrypt failed with {password}")

    monkeypatch.setattr(auth_mod.audible.Authenticator, "from_file", classmethod(from_file))
    monkeypatch.setattr(auth_mod.getpass, "getpass", lambda prompt="": "hunter2")
    with pytest.raises(auth_mod.AuthError) as ei:
        auth_mod.import_file(src, "p")
    assert "hunter2" not in str(ei.value) and ei.value.__cause__ is None and ei.value.__suppress_context__

    config.auth_file("p").write_text("{}")
    with pytest.raises(auth_mod.AuthError) as ei:
        auth_mod.load("p")
    assert "hunter2" not in str(ei.value)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_force_keeps_a_larger_custom_cover(tmp_path, monkeypatch, png):
    book = tmp_path / "b.m4b"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=22050:cl=mono",
            "-t",
            "1",
            "-c:a",
            "aac",
            "-f",
            "mp4",
            str(book),
        ],
        check=True,
    )
    custom, audible = png(3000, 0), png(2400, 255)
    f = MP4(book)
    if f.tags is None:
        f.add_tags()
    f.tags["covr"] = [MP4Cover(custom, imageformat=MP4Cover.FORMAT_PNG)]
    f.save()
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: (audible, (2400, 2400, MP4Cover.FORMAT_PNG)))
    item = {"asin": "B1", "title": "T", "authors": [{"name": "A"}]}

    changed = tagger.stamp(book, item, tagger.TagOptions(force=True))
    assert bytes(MP4(book).tags["covr"][0]) == custom
    assert any(c.startswith("cover-kept") for c in changed)
    tagger.stamp(book, item, tagger.TagOptions(force_covers=True))
    assert bytes(MP4(book).tags["covr"][0]) == audible


@pytest.mark.parametrize("bad", ["a/../../x", "../up", "x\\y", "", ".hidden", "a b"])
def test_profile_names_cannot_escape_the_home(bad, home):
    if bad == "":
        config.set_profile(bad)  # empty means default
        assert config.library_cache_file() == home / "cache" / "library.json"
        return
    with pytest.raises(ValueError):
        config.set_profile(bad)


def test_cli_rejects_a_path_like_profile(home):
    from typer.testing import CliRunner

    result = CliRunner().invoke(cli.app, ["--profile", "../x", "library", "list"])
    assert result.exit_code == 2 and "invalid profile name" in result.output


def test_autherror_from_a_command_is_a_message(home, monkeypatch, capsys):
    import sys

    def boom(*a, **k):
        raise auth_mod.AuthError("couldn't open auth-default.json (wrong password?)")

    # Raise from inside a real command so the real Typer app's handling is used.
    monkeypatch.setattr(cli, "open_session", boom)
    monkeypatch.setattr(sys, "argv", ["stacks", "library", "sync"])
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert ei.value.code == 1
    out = capsys.readouterr()
    assert "wrong password" in out.out + out.err
    assert "Traceback" not in out.out + out.err


def test_invalid_profile_with_an_old_auth_file_says_what_to_rename(home):
    (config.home_dir() / "auth-my account.json").write_text("{}")
    with pytest.raises(ValueError) as ei:
        config.set_profile("my account")
    assert "rename" in str(ei.value) and "auth-my account.json" in str(ei.value)


def test_invalid_profile_without_a_file_has_no_rename_hint(home):
    with pytest.raises(ValueError) as ei:
        config.set_profile("my account")
    assert "rename" not in str(ei.value)


def test_menu_run_selects_the_profile(home, monkeypatch):
    from stacks import interactive

    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"locked": True, "path": "x", "error": "e"})
    interactive.run("spouse")
    assert "profile-spouse" in str(config.library_cache_file())


def test_invalid_profile_too_long_for_a_filename_is_still_a_valueerror(home):
    with pytest.raises(ValueError):
        config.set_profile("a b" * 200)
