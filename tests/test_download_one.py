import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4, MP4FreeForm

from stacks import api, downloader
from stacks.tagger import FF

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")

DUNE = {"asin": "B000000001", "title": "Dune", "authors": [{"name": "Frank Herbert"}]}
DUNE_DRAMA = {"asin": "B000000002", "title": "Dune", "authors": [{"name": "Frank Herbert"}]}


def _codec(path):
    return subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "default=nw=1:nk=1",
            str(path),
        ],
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def fake_mp3_download(monkeypatch, tmp_path):
    """resolve_download -> a DRM-free MP3; the 'download' writes a real MP3."""
    src = tmp_path / "src.mp3"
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
            "libmp3lame",
            str(src),
        ],
        check=True,
    )
    calls = []
    monkeypatch.setattr(
        api,
        "resolve_download",
        lambda auth, client, asin, quality="high": (
            calls.append(asin) or api.DownloadTarget(asin=asin, url="x", codec="MP3")
        ),
    )
    monkeypatch.setattr(
        downloader, "_stream_to_file", lambda url, dest, on_progress=None, cancel=None: shutil.copy(src, dest)
    )
    return calls


def _tag_asin(path, asin):
    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    f.tags[f"----:{FF}:ASIN"] = [MP4FreeForm(asin.encode())]
    f.save()


def test_dest_filenames_disambiguate_collisions():
    names = downloader.dest_filenames(
        [DUNE, DUNE_DRAMA, {"asin": "B000000003", "title": "Other", "authors": [{"name": "X"}]}]
    )
    assert names == {
        "B000000001": "Frank Herbert - Dune_B000000001.m4b",
        "B000000002": "Frank Herbert - Dune_B000000002.m4b",
        "B000000003": "X - Other.m4b",
    }


def test_mp3_book_is_reencoded_to_aac_and_scratch_is_cleaned(tmp_path, fake_mp3_download):
    dest = tmp_path / "out"
    r = downloader.download_one(None, None, DUNE, dest, fix_chapters=False)
    assert r.ok and r.error is None
    assert r.path.name == "Frank Herbert - Dune.m4b"
    assert _codec(r.path) == "aac"
    assert [p.name for p in dest.iterdir()] == ["Frank Herbert - Dune.m4b"]  # no .stacks-* left


def test_other_edition_on_disk_gets_asin_name(tmp_path, fake_mp3_download):
    dest = tmp_path / "out"
    first = downloader.download_one(None, None, DUNE, dest, fix_chapters=False)
    _tag_asin(first.path, DUNE["asin"])

    second = downloader.download_one(None, None, DUNE_DRAMA, dest, fix_chapters=False)
    assert second.ok and second.path.name == "Frank Herbert - Dune_B000000002.m4b"
    assert first.path.exists()

    again = downloader.download_one(None, None, DUNE, dest, fix_chapters=False)
    assert again.error == "already downloaded" and again.path == first.path
    assert again.existing and not first.existing and not second.existing


def test_force_replaces_an_existing_file(tmp_path, fake_mp3_download):
    dest = tmp_path / "out"
    dest.mkdir()
    broken = dest / "Frank Herbert - Dune.m4b"
    broken.write_bytes(b"truncated junk")

    assert downloader.download_one(None, None, DUNE, dest, fix_chapters=False).error == "already downloaded"
    r = downloader.download_one(None, None, DUNE, dest, fix_chapters=False, force=True)
    assert r.ok and r.error is None and not r.existing and _codec(broken) == "aac"


def test_download_many_dedupes_and_names_editions(tmp_path, fake_mp3_download, monkeypatch):
    results = downloader.download_many(None, None, [DUNE, DUNE_DRAMA, DUNE], tmp_path, workers=2, fix_chapters=False)
    assert sorted(r.path.name for r in results) == [
        "Frank Herbert - Dune_B000000001.m4b",
        "Frank Herbert - Dune_B000000002.m4b",
    ]
    assert sorted(fake_mp3_download) == ["B000000001", "B000000002"]


def test_a_download_much_shorter_than_the_book_fails(tmp_path, fake_mp3_download):
    """The stream may arrive without Content-Length and only the first 30 s
    are decoded, so a cut-short book is caught by its runtime."""
    dest = tmp_path / "out"
    r = downloader.download_one(None, None, {**DUNE, "runtime_length_min": 600}, dest, fix_chapters=False)
    assert not r.ok and "cut short" in r.error
    assert "runtime is wrong" in r.error and "stacks library sync" in r.error
    assert list(dest.iterdir()) == []  # nothing placed, scratch removed


def test_a_download_matching_the_book_runtime_passes(tmp_path, fake_mp3_download):
    # the fake book is 1 s long: within the 3-minute tolerance of a 2-minute runtime
    r = downloader.download_one(None, None, {**DUNE, "runtime_length_min": 2}, tmp_path, fix_chapters=False)
    assert r.ok and r.error is None


@pytest.mark.parametrize("runtime", [None, 0, "600", True])
def test_no_usable_runtime_means_no_length_check(tmp_path, fake_mp3_download, runtime):
    r = downloader.download_one(None, None, {**DUNE, "runtime_length_min": runtime}, tmp_path, fix_chapters=False)
    assert r.ok and r.error is None
