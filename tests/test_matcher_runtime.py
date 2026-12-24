import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.mp4 import MP4

from stacks import matcher
from stacks.matcher import build_index, match

LIBRARY = [{"asin": "B0UNABRIDG", "title": "The Count of Monte Cristo", "runtime_length_min": 1260}]


def _match(minutes):
    by_asin, by_title = build_index(LIBRARY)
    return match(Path("x.m4b"), {"\xa9nam": ["The Count of Monte Cristo"]}, minutes, by_asin, by_title)


def test_unique_title_with_a_clearly_different_runtime_is_rejected():
    r = _match(120)  # a 2 h dramatization against a 21 h reading
    assert r.item is None
    assert "120" in r.how and "1260" in r.how
    assert len(r.how) <= 40 or r.how.index("1260") < 40  # the tables cut reasons at 40 chars


@pytest.mark.parametrize("minutes", [1260, 1260 - 60, 1260 + 60, None])
def test_unique_title_within_five_percent_or_unknown_runtime_still_matches(minutes):
    assert _match(minutes).item["asin"] == "B0UNABRIDG"


def test_short_book_uses_the_absolute_tolerance():
    by_asin, by_title = build_index([{"asin": "B0SHORT001", "title": "Short", "runtime_length_min": 20}])
    tags = {"\xa9nam": ["Short"]}
    assert match(Path("x.m4b"), tags, 22.5, by_asin, by_title).item is not None
    assert match(Path("x.m4b"), tags, 24, by_asin, by_title).item is None


def test_runtime_rejection_reason_survives_the_fallbacks(tmp_path, monkeypatch):
    f = tmp_path / "book.m4b"
    f.write_bytes(b"")

    class Fake:
        tags = {"\xa9nam": ["The Count of Monte Cristo"]}  # noqa: RUF012 - a read-only fake

        class info:
            length = 120 * 60

    monkeypatch.setattr(matcher, "MP4", lambda p: Fake)
    by_asin, by_title = build_index(LIBRARY)
    r = matcher.match_file(f, by_asin, by_title)
    assert r.item is None and "1260" in r.how


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_duration_comes_from_mutagen_without_ffprobe(tmp_path, monkeypatch):
    f = tmp_path / "book.m4b"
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
            "6",
            "-c:a",
            "aac",
            "-f",
            "mp4",
            str(f),
        ],
        check=True,
    )

    def no_subprocess(*a, **k):
        raise AssertionError("matcher must not shell out")

    monkeypatch.setattr(subprocess, "run", no_subprocess)
    monkeypatch.setattr(subprocess, "Popen", no_subprocess)
    assert matcher.duration_minutes(MP4(f)) == pytest.approx(0.1, abs=0.01)
