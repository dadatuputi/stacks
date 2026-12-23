import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4, MP4Cover

from stacks import auth as auth_mod, doctor, interactive, matcher, tagger
from stacks.utils import sanitize

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def _m4b(path):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono",
                    "-t", "1", "-c:a", "aac", "-f", "mp4", str(path)], check=True)
    return path


def test_cancelling_the_encrypt_prompt_cancels_import(monkeypatch, tmp_path):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": False, "path": "x"})
    monkeypatch.setattr(interactive, "_select", lambda *a, **k: "import")
    monkeypatch.setattr(interactive, "_text", lambda *a, **k: str(tmp_path / "auth.txt"))
    monkeypatch.setattr(interactive, "_confirm", lambda *a, **k: None)  # Ctrl-C
    monkeypatch.setattr(auth_mod, "import_file", lambda *a, **k: pytest.fail("imported after a cancel"))
    interactive.run("p")


def test_online_doctor_runs_without_a_spinner(monkeypatch):
    monkeypatch.setattr(interactive, "_confirm", lambda *a, **k: True)
    monkeypatch.setattr(interactive.console, "status", lambda *a, **k: pytest.fail("spinner over a prompt"))
    monkeypatch.setattr(doctor, "run_checks", lambda profile, online: [])
    import stacks.cli as cli
    monkeypatch.setattr(cli, "render_doctor", lambda checks: None)
    interactive._menu_doctor("p")


@pytest.mark.parametrize("raw, maxlen", [("長" * 90, 90), ("Ünïcödé " * 20, 90), ("é" * 60, 60)])
def test_sanitize_caps_utf8_bytes(raw, maxlen):
    out = sanitize(raw, maxlen)
    assert len(out.encode("utf-8")) <= maxlen and out


def test_sanitize_ascii_unchanged():
    title = "A" * 90
    assert sanitize(title, 90) == title


@needs_ffmpeg
def test_force_covers_replaces_a_same_size_cover(tmp_path, monkeypatch):
    book = _m4b(tmp_path / "b.m4b")
    png = lambda colour: (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + (100).to_bytes(4, "big") * 2 + colour)
    f = MP4(book)
    if f.tags is None:
        f.add_tags()
    f.tags["covr"] = [MP4Cover(png(b"old"), imageformat=MP4Cover.FORMAT_PNG)]
    f.save()
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: (png(b"new"), "image/png", (100, 100)))
    item = {"asin": "B1", "title": "T", "authors": [{"name": "A"}]}

    tagger.stamp(book, item, tagger.TagOptions())
    assert bytes(MP4(book).tags["covr"][0]).endswith(b"old")
    tagger.stamp(book, item, tagger.TagOptions(force_covers=True))
    assert bytes(MP4(book).tags["covr"][0]).endswith(b"new")


def test_enrich_continues_past_a_file_that_fails(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from stacks import catalog, cli

    for n in ("a", "b", "c"):
        (tmp_path / f"{n}.m4b").write_bytes(b"x")
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [{"asin": "B1", "title": "T"}])
    monkeypatch.setattr(matcher, "match_file", lambda f, a, t: matcher.MatchResult({"asin": "B1", "title": "T"}, "asin"))
    stamped = []

    def stamp(f, item, opts):
        if f.name == "b.m4b":
            raise PermissionError(13, "read-only")
        stamped.append(f.name)
        return ["title"]

    monkeypatch.setattr(tagger, "stamp", stamp)
    result = CliRunner().invoke(cli.app, ["enrich", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert stamped == ["a.m4b", "c.m4b"]
    assert "couldn't be tagged" in result.output


@needs_ffmpeg
def test_downloaded_file_carries_its_asin(tmp_path):
    from stacks import downloader, organizer

    book = _m4b(tmp_path / "b.m4b")
    downloader._tag_asin(book, "B0TAGGED01")
    assert organizer.file_asin(book) == "B0TAGGED01"
