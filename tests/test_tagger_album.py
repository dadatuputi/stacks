import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4

from stacks import tagger

MOSSFLOWER = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "series": [{"title": "Redwall", "sequence": "2"}],
}


@pytest.mark.parametrize(
    "series, expected",
    [
        ({"title": "Redwall", "sequence": "2"}, "Redwall #2"),
        ({"title": "Redwall", "sequence": " "}, "Redwall"),
        ({"title": "", "sequence": "2"}, None),
        ({}, None),
    ],
)
def test_grouping(series, expected):
    assert tagger._grouping(series) == expected


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_album_is_the_book_title_and_series_goes_to_grouping(tmp_path):
    book = tmp_path / "book.m4b"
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

    tagger.stamp(book, MOSSFLOWER, tagger.TagOptions(covers=False))
    tags = MP4(book).tags
    assert tags["\xa9alb"] == ["Mossflower"]
    assert tags["\xa9grp"] == ["Redwall #2"]

    standalone = dict(MOSSFLOWER, title="The Bellmaker", series=[])
    tagger.stamp(book, standalone, tagger.TagOptions(covers=False, force=True))
    assert MP4(book).tags["\xa9alb"] == ["The Bellmaker"]
    assert "\xa9grp" not in MP4(book).tags


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_rerun_fixes_a_series_name_album_without_force(tmp_path):
    book = tmp_path / "book.m4b"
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
            "-metadata",
            "album=Redwall",
            "-f",
            "mp4",
            str(book),
        ],
        check=True,
    )
    changed = tagger.stamp(book, MOSSFLOWER, tagger.TagOptions(covers=False))
    assert "album" in changed
    assert MP4(book).tags["\xa9alb"] == ["Mossflower"]
