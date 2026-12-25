"""Tests for downloader.py: downloads, cancellation, file names and remuxing."""

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from stacks import api, downloader, organizer
from stacks.utils import sanitize


def test_ctrl_c_drops_the_queue(tmp_path, monkeypatch):
    started = []
    gate = threading.Event()

    def fake_one(auth, client, item, dest_dir, cancel=None, **kw):
        started.append(item["asin"])
        if item["asin"] == "B000000000":
            return downloader.DownloadResult(item["asin"], "t", None, True)
        gate.wait(2)  # a book still in flight
        return downloader.DownloadResult(item["asin"], "t", None, False, "cancelled" if cancel.is_set() else None)

    monkeypatch.setattr(downloader, "require_ffmpeg", lambda: None)
    monkeypatch.setattr(downloader, "download_one", fake_one)
    items = [{"asin": f"B{i:09d}", "title": f"T{i}"} for i in range(50)]

    def on_done(result):
        gate.set()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        downloader.download_many(None, None, items, tmp_path, workers=2, on_task_done=on_done)
    assert len(started) <= 3  # the rest of the 50 never started


def test_stream_stops_when_cancelled(tmp_path):
    ev = threading.Event()
    ev.set()
    with pytest.raises(downloader.DownloadError, match="cancelled"):
        downloader._stream_to_file("https://x.invalid/a", tmp_path / "a", cancel=ev)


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


def test_names_that_already_fit_are_unchanged():
    item = {
        "asin": "B000000001",
        "title": "Les Misérables — Édition intégrale " * 3,
        "authors": [{"name": "Victor Hugo"}],
    }
    assert downloader._dest_filename(item) == f"Victor Hugo - {sanitize(item['title'], 90)}.m4b"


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


def test_plain_name_copy_of_same_book_is_not_fetched_again(tmp_path, monkeypatch):
    item = {"asin": "B000000001", "title": "Dune", "authors": [{"name": "Frank Herbert"}]}
    plain = tmp_path / "Frank Herbert - Dune.m4b"
    plain.write_bytes(b"x")
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B000000001" if p == plain else None)
    monkeypatch.setattr(api, "resolve_download", lambda *a, **k: pytest.fail("should not download"))
    r = downloader.download_one(None, None, item, tmp_path, filename="Frank Herbert - Dune_B000000001.m4b")
    assert r.error == "already downloaded" and r.path == plain


def test_stale_scratch_is_removed_fresh_is_kept(tmp_path):
    old = tmp_path / ".stacks-old"
    new = tmp_path / ".stacks-new"
    for d in (old, new):
        d.mkdir()
        (d / "part.aaxc").write_bytes(b"x")
    past = time.time() - downloader.STALE_SCRATCH_S - 60
    os.utime(old, (past, past))
    downloader._clean_stale_scratch(tmp_path)
    assert not old.exists() and new.exists()


@pytest.mark.parametrize("missing", ["ffmpeg", "ffprobe"])
def test_a_batch_without_ffmpeg_or_ffprobe_fails_before_downloading(monkeypatch, tmp_path, missing):
    """Every download is checked with ffprobe after the remux: without it,
    each book used to fail only after its whole file had been fetched."""
    monkeypatch.setattr(downloader.shutil, "which", lambda tool: None if tool == missing else f"/usr/bin/{tool}")
    monkeypatch.setattr(downloader, "download_one", lambda *a, **k: pytest.fail("downloaded without " + missing))
    with pytest.raises(downloader.DownloadError, match=f"{missing} is not on your PATH"):
        downloader.download_many(None, None, [{"asin": "B000000001", "title": "T"}], tmp_path)
