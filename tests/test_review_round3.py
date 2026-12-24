import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.mp4 import MP4, MP4Cover

from stacks import auth as auth_mod, doctor, interactive, matcher, tagger
from stacks.utils import sanitize

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def _m4b(path):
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
            str(path),
        ],
        check=True,
    )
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
    monkeypatch.setattr(interactive, "render_doctor", lambda checks: None)
    interactive._menu_doctor("p")


def test_long_non_latin_names_fit_the_filesystem():
    from stacks import downloader, organizer

    item = {
        "asin": "B000000001",
        "title": "長" * 90,
        "authors": [{"name": "著" * 60}],
        "narrators": [{"name": "語" * 50}],
    }
    for with_asin in (False, True):
        name = downloader._dest_filename(item, with_asin=with_asin)
        assert len((name + ".part").encode("utf-8")) <= 255 and name.endswith(".m4b")
    e = organizer.plan({item["asin"]: item}, {Path("x.m4b"): item["asin"]}, {})[0]
    assert len((e.m4b_name + ".part").encode("utf-8")) <= 255
    assert len(e.dir.parts[-1].encode("utf-8")) <= 255


def test_long_cjk_editions_keep_their_disambiguating_suffix():
    from stacks import organizer

    a = {"asin": "B00000000A", "title": "長" * 90, "authors": [{"name": "著者"}], "narrators": [{"name": "語一"}]}
    b = dict(a, asin="B00000000B", narrators=[{"name": "語二"}])
    entries = organizer.plan({a["asin"]: a, b["asin"]: b}, {Path("a.m4b"): a["asin"], Path("b.m4b"): b["asin"]}, {})
    names = {e.book for e in entries}
    assert len(names) == 2
    assert all(n.endswith(("(語一)", "(語二)")) for n in names)
    assert all(len((n + ".m4b.part").encode("utf-8")) <= 255 for n in names)
    taken = organizer.book_name(entries[0].base, " [B00000000B]")
    assert taken.endswith("[B00000000B]") and len(taken.encode("utf-8")) <= organizer._BOOK_BYTES


def test_names_that_already_fit_are_unchanged():
    from stacks import downloader

    item = {"asin": "B1", "title": "Les Misérables — Édition intégrale " * 3, "authors": [{"name": "Victor Hugo"}]}
    assert downloader._dest_filename(item) == f"Victor Hugo - {sanitize(item['title'], 90)}.m4b"


@needs_ffmpeg
def test_force_covers_replaces_a_same_size_cover(tmp_path, monkeypatch, png):
    book = _m4b(tmp_path / "b.m4b")
    old, new = png(100, 0), png(100, 255)
    f = MP4(book)
    if f.tags is None:
        f.add_tags()
    f.tags["covr"] = [MP4Cover(old, imageformat=MP4Cover.FORMAT_PNG)]
    f.save()
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: (new, (100, 100, MP4Cover.FORMAT_PNG)))
    item = {"asin": "B1", "title": "T", "authors": [{"name": "A"}]}

    tagger.stamp(book, item, tagger.TagOptions())
    assert bytes(MP4(book).tags["covr"][0]) == old
    tagger.stamp(book, item, tagger.TagOptions(force_covers=True))
    assert bytes(MP4(book).tags["covr"][0]) == new


def test_enrich_continues_past_a_file_that_fails(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from stacks import catalog, cli

    for n in ("a", "b", "c"):
        (tmp_path / f"{n}.m4b").write_bytes(b"x")
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [{"asin": "B1", "title": "T"}])
    monkeypatch.setattr(
        matcher, "match_file", lambda f, a, t: matcher.MatchResult({"asin": "B1", "title": "T"}, "asin")
    )
    stamped = []

    def stamp(f, item, opts):
        if f.name == "b.m4b":
            raise PermissionError(13, "read-only")
        stamped.append(f.name)
        return ["title"]

    monkeypatch.setattr(tagger, "stamp", stamp)
    result = CliRunner().invoke(cli.app, ["enrich", str(tmp_path)])
    assert result.exit_code == 1, result.output  # scripts can see the failure
    assert stamped == ["a.m4b", "c.m4b"]
    assert "couldn't be tagged" in result.output


@needs_ffmpeg
def test_downloaded_file_keeps_its_asin_through_chapter_injection(tmp_path, monkeypatch):
    from stacks import api, downloader, organizer

    src = _m4b(tmp_path / "src.m4b")  # no chapters, so the fallback runs
    monkeypatch.setattr(
        api, "resolve_download", lambda *a, **k: api.DownloadTarget(asin="B0TAGGED01", url="x", codec="MP4")
    )
    monkeypatch.setattr(
        downloader, "_stream_to_file", lambda url, dest, on_progress=None, cancel=None: shutil.copy(src, dest)
    )
    monkeypatch.setattr(
        api,
        "fetch_chapters",
        lambda client, asin: {
            "chapter_info": {
                "chapters": [
                    {"start_offset_ms": 0, "length_ms": 500, "title": "One"},
                    {"start_offset_ms": 500, "length_ms": 500, "title": "Two"},
                ]
            }
        },
    )
    r = downloader.download_one(
        None, None, {"asin": "B0TAGGED01", "title": "T", "authors": [{"name": "A"}]}, tmp_path / "out"
    )
    assert r.ok and r.error is None
    assert downloader._has_titled_chapters(r.path)
    assert organizer.file_asin(r.path) == "B0TAGGED01"
