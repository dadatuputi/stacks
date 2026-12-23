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
    assert config.activation_bytes_file() != home / "activation_bytes"
    assert catalog.load_cached_items() == []
    config.library_cache_file().write_text('{"items": [{"asin": "B1"}]}')

    config.set_profile("default")
    assert [i["asin"] for i in catalog.load_cached_items()] == ["A1"]


def test_cli_profile_option_selects_the_cache(home, monkeypatch):
    from typer.testing import CliRunner

    seen = {}
    monkeypatch.setattr(catalog, "load_cached_items", lambda: seen.setdefault("path", config.library_cache_file()) and [])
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
def test_force_keeps_a_larger_custom_cover(tmp_path, monkeypatch):
    book = tmp_path / "b.m4b"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono",
                    "-t", "1", "-c:a", "aac", "-f", "mp4", str(book)], check=True)
    png = lambda px, tag: b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + px.to_bytes(4, "big") * 2 + tag
    f = MP4(book)
    if f.tags is None:
        f.add_tags()
    f.tags["covr"] = [MP4Cover(png(3000, b"custom"), imageformat=MP4Cover.FORMAT_PNG)]
    f.save()
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: (png(2400, b"audible"), "image/png", (2400, 2400)))
    item = {"asin": "B1", "title": "T", "authors": [{"name": "A"}]}

    changed = tagger.stamp(book, item, tagger.TagOptions(force=True))
    assert bytes(MP4(book).tags["covr"][0]).endswith(b"custom")
    assert any(c.startswith("cover-kept") for c in changed)
    tagger.stamp(book, item, tagger.TagOptions(force_covers=True))
    assert bytes(MP4(book).tags["covr"][0]).endswith(b"audible")
