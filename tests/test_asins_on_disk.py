import json

from mutagen.mp4 import MP4, MP4FreeForm
import pytest
import shutil
import subprocess

from stacks import organizer
from stacks.tagger import FF


def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not really audio")
    return path


def test_sidecar_identifies_an_organized_book(tmp_path):
    book = _touch(tmp_path / "Brian Jacques" / "Brian Jacques - Mossflower" / "Mossflower.m4b")
    (book.parent / "audible.json").write_text(json.dumps({"asin": "B002V8MHS2", "title": "Mossflower"}))
    assert organizer.asins_on_disk([tmp_path]) == {"B002V8MHS2": book}


def test_filename_asin_and_missing_roots(tmp_path):
    book = _touch(tmp_path / "flat" / "Brian Jacques - Redwall_B002V1O3XG.m4b")
    _touch(tmp_path / "flat" / "._Brian Jacques - Redwall_B002V1O3XG.m4b")  # AppleDouble
    _touch(tmp_path / "flat" / "no asin here.m4b")
    found = organizer.asins_on_disk([tmp_path / "flat", tmp_path / "does-not-exist"])
    assert found == {"B002V1O3XG": book}


def test_sidecar_ignored_when_folder_holds_several_books(tmp_path):
    folder = tmp_path / "Mixed"
    _touch(folder / "a.m4b")
    _touch(folder / "b_B000000002.m4b")
    (folder / "audible.json").write_text(json.dumps({"asin": "B000000001"}))
    assert set(organizer.asins_on_disk([tmp_path])) == {"B000000002"}


def test_bad_sidecar_falls_back(tmp_path):
    book = _touch(tmp_path / "Book" / "Book_B000000003.m4b")
    (book.parent / "audible.json").write_text("{not json")
    assert organizer.asins_on_disk([tmp_path]) == {"B000000003": book}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_asin_tag_is_read(tmp_path):
    book = tmp_path / "Someone" / "Renamed by hand.m4b"
    book.parent.mkdir()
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
    f = MP4(book)
    if f.tags is None:
        f.add_tags()
    f.tags[f"----:{FF}:ASIN"] = [MP4FreeForm(b"B0TAGGED01")]
    f.save()
    assert organizer.asins_on_disk([tmp_path]) == {"B0TAGGED01": book}


def test_run_downloads_skips_books_on_disk(tmp_path, monkeypatch):
    from stacks import interactive

    book = _touch(tmp_path / "A" / "A - One" / "One.m4b")
    (book.parent / "audible.json").write_text(json.dumps({"asin": "B000000001"}))
    called = {}
    monkeypatch.setattr(
        interactive.downloader,
        "download_many",
        lambda auth, client, items, *a, **k: called.setdefault("items", items) and [],
    )

    items = [{"asin": "B000000001", "title": "One"}, {"asin": "B000000002", "title": "Two"}]
    interactive.run_downloads(None, None, items, tmp_path, "high", 1, False, False, False)
    assert [i["asin"] for i in called["items"]] == ["B000000002"]

    called.clear()
    interactive.run_downloads(None, None, items, tmp_path, "high", 1, False, False, False, skip_existing=False)
    assert len(called["items"]) == 2


def test_flat_file_in_dest_still_goes_through_download(tmp_path, monkeypatch):
    """A flat file at the top of the download folder is left to the
    downloader, which reports it as already downloaded so organize/enrich
    still run on a rerun."""
    from stacks import interactive

    _touch(tmp_path / "Someone - One.m4b")  # the downloader's own name for item One
    _touch(tmp_path / "renamed by hand_B000000003.m4b")
    lib = tmp_path / "elsewhere"
    _touch(lib / "B" / "B - Two" / "Two_B000000002.m4b")
    called = {}
    monkeypatch.setattr(
        interactive.downloader,
        "download_many",
        lambda auth, client, items, *a, **k: called.setdefault("items", items) and [],
    )

    items = [
        {"asin": "B000000001", "title": "One", "authors": [{"name": "Someone"}]},
        {"asin": "B000000002", "title": "Two"},
        {"asin": "B000000003", "title": "Three"},
    ]
    interactive.run_downloads(
        None, None, items, tmp_path / "dest-does-not-matter", "high", 1, False, False, False, library_roots=[lib]
    )
    assert [i["asin"] for i in called["items"]] == ["B000000001", "B000000003"]

    called.clear()
    interactive.run_downloads(None, None, items, tmp_path, "high", 1, False, False, False)
    # the downloader's own file passes through; the renamed flat file and the
    # nested one are skipped
    assert [i["asin"] for i in called["items"]] == ["B000000001"]


def test_scratch_and_hidden_dirs_are_ignored(tmp_path):
    _touch(tmp_path / ".stacks-abc123" / "Someone - Busy_B000000009.m4b")
    _touch(tmp_path / "A" / ".hidden" / "x_B000000008.m4b")
    assert organizer.asins_on_disk([tmp_path]) == {}
