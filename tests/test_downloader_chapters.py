import json
import shutil
import subprocess

import pytest

from stacks import downloader

# The shape api.fetch_chapters returns: the content_metadata dict, chapters
# under chapter_info (as audible-cli and Audible's metadata endpoint send it).
PAYLOAD = {
    "chapter_info": {
        "brandIntroDurationMs": 2043,
        "is_accurate": True,
        "runtime_length_ms": 3000,
        "chapters": [
            {"length_ms": 1000, "start_offset_ms": 0, "start_offset_sec": 0, "title": "Opening Credits"},
            {
                "length_ms": 1000,
                "start_offset_ms": 1000,
                "start_offset_sec": 1,
                "title": "Chapter 1; or, The = Sign #1",
            },
            {"length_ms": 1000, "start_offset_ms": 2000, "start_offset_sec": 2, "title": "End Credits"},
        ],
    },
    "content_reference": {"asin": "B0TEST"},
}


def test_ffmetadata_reads_chapters_under_chapter_info():
    text = downloader.chapters_ffmetadata(PAYLOAD)
    assert text.startswith(";FFMETADATA1\n")
    assert text.count("[CHAPTER]") == 3
    assert "START=1000\nEND=2000\n" in text
    # FFMETADATA special characters are escaped
    assert "title=Chapter 1\\; or, The \\= Sign \\#1" in text


def test_ffmetadata_flattens_nested_chapters():
    nested = {
        "chapter_info": {
            "chapters": [
                {
                    "start_offset_ms": 0,
                    "length_ms": 500,
                    "title": "Part One",
                    "chapters": [{"start_offset_ms": 500, "length_ms": 500, "title": "One"}],
                },
            ]
        }
    }
    text = downloader.chapters_ffmetadata(nested)
    assert text.count("[CHAPTER]") == 2
    assert text.index("title=Part One") < text.index("title=One")


@pytest.mark.parametrize(
    "payload", [None, {}, {"chapter_info": {}}, {"chapter_info": {"chapters": []}}, {"chapters": "nope"}]
)
def test_ffmetadata_none_without_chapters(payload):
    assert downloader.chapters_ffmetadata(payload) is None


def test_inject_chapters_is_best_effort_on_empty_payload(tmp_path):
    assert downloader._inject_chapters(tmp_path / "missing.m4b", {}) is False


needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe not installed"
)


@needs_ffmpeg
def test_inject_chapters_round_trip_keeps_tags(tmp_path):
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
            "3",
            "-c:a",
            "aac",
            "-metadata",
            "title=Mossflower",
            "-metadata",
            "artist=Brian Jacques",
            "-f",
            "mp4",
            str(book),
        ],
        check=True,
    )
    assert not downloader._has_titled_chapters(book)

    assert downloader._inject_chapters(book, PAYLOAD) is True

    probe = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-of", "json", "-show_chapters", "-show_format", str(book)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    titles = [c["tags"]["title"] for c in probe["chapters"]]
    assert titles == ["Opening Credits", "Chapter 1; or, The = Sign #1", "End Credits"]
    assert [float(c["start_time"]) for c in probe["chapters"]] == [0.0, 1.0, 2.0]
    # the book's own tags survive the chapter mux
    tags = {k.lower(): v for k, v in probe["format"]["tags"].items()}
    assert tags["title"] == "Mossflower"
    assert tags["artist"] == "Brian Jacques"
    assert downloader._has_titled_chapters(book)
