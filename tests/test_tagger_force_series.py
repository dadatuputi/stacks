import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4, MP4FreeForm

from stacks import tagger

FF = tagger.FF
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
NO_COVERS = tagger.TagOptions(covers=False)
FORCE = tagger.TagOptions(covers=False, force=True)

ITEM = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "series": [{"title": "Redwall", "sequence": "2"}],
    "publisher_name": "Recorded Books",
    "release_date": "2004-10-29",
    "publication_datetime": "1988-01-01T00:00:00Z",
    "rating": {"overall_distribution": {"display_average_rating": "4.8"}},
}


@pytest.fixture
def book(tmp_path):
    path = tmp_path / "book.m4b"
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


def _ff(path, key):
    values = MP4(path).tags.get(f"----:{FF}:{key}")
    return bytes(values[0]).decode() if values else None


def _edit(path, **tags):
    f = MP4(path)
    for k, v in tags.items():
        f.tags[k] = v
    f.save()


# --- 1. --force ---------------------------------------------------------------


@needs_ffmpeg
def test_rerun_without_force_keeps_hand_edits_but_migrates_owned_tags(book):
    tagger.stamp(book, ITEM, NO_COVERS)
    _edit(
        book,
        **{
            "\xa9nam": ["My Title"],
            "\xa9ART": ["Me"],
            "\xa9day": ["1999"],
            f"----:{FF}:PUBLISHER": [MP4FreeForm(b"Mine")],
            "\xa9alb": ["Redwall"],
            "\xa9grp": ["Old"],
            "trkn": [(9, 0)],
        },
    )

    moved = dict(ITEM, series=[{"title": "Redwall Saga", "sequence": "3"}])
    changed = tagger.stamp(book, moved, NO_COVERS)
    t = MP4(book).tags
    assert t["\xa9nam"] == ["My Title"] and t["\xa9ART"] == ["Me"] and t["\xa9day"] == ["1999"]
    assert _ff(book, "PUBLISHER") == "Mine"
    # stacks-owned: grouping and every series atom follow the library; the
    # album follows the kept title, so the two never disagree
    assert t["\xa9alb"] == ["My Title"] and t["\xa9grp"] == ["Redwall Saga #3"]
    assert t["trkn"] == [(3, 0)] and t["\xa9mvn"] == ["Redwall Saga"] and t["\xa9mvi"] == [3]
    assert _ff(book, "SERIES") == "Redwall Saga" and _ff(book, "SERIES-PART") == "3"
    assert "title" not in changed and "publisher" not in changed

    tagger.stamp(book, moved, FORCE)
    t = MP4(book).tags
    assert t["\xa9nam"] == ["Mossflower"] and t["\xa9ART"] == ["Brian Jacques"]
    assert t["\xa9alb"] == ["Mossflower"]
    assert _ff(book, "PUBLISHER") == "Recorded Books"


@needs_ffmpeg
def test_missing_tags_are_filled_without_force(book):
    tagger.stamp(book, ITEM, NO_COVERS)
    f = MP4(book)
    del f.tags["\xa9wrt"]
    del f.tags[f"----:{FF}:PUBLISHER"]
    f.save()
    changed = tagger.stamp(book, ITEM, NO_COVERS)
    assert sorted(changed) == ["narrator", "publisher"]


# --- 5. trkn, ©mvn, ©mvi ------------------------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize("seq", ["inf", "nan", "-2", "0", "70000", "1.5", "1e3", "²", " ", "IV"])
def test_bad_sequence_drops_numeric_series_atoms_and_keeps_stamping(book, seq):
    tagger.stamp(book, ITEM, NO_COVERS)
    assert MP4(book).tags["trkn"] == [(2, 0)]

    item = dict(ITEM, series=[{"title": "Redwall", "sequence": seq}])
    changed = tagger.stamp(book, item, NO_COVERS)
    t = MP4(book).tags
    for key in ("trkn", "\xa9mvn", "\xa9mvi"):
        assert key not in t, key
    assert "-tracknum" in changed
    assert _ff(book, "ASIN") == ITEM["asin"]  # the stamp itself went through
    if seq.strip():
        assert t["\xa9grp"] == [f"Redwall #{seq.strip()}"]


@needs_ffmpeg
def test_largest_track_number_round_trips(book):
    tagger.stamp(book, dict(ITEM, series=[{"title": "Big", "sequence": "65535"}]), NO_COVERS)
    t = MP4(book).tags
    assert t["trkn"] == [(65535, 0)] and t["\xa9mvi"] == [65535] and t["\xa9mvn"] == ["Big"]


@needs_ffmpeg
def test_movement_atoms_written_and_removed_with_the_series(book):
    tagger.stamp(book, ITEM, NO_COVERS)
    t = MP4(book).tags
    assert t["\xa9mvn"] == ["Redwall"] and t["\xa9mvi"] == [2]

    changed = tagger.stamp(book, dict(ITEM, series=[]), NO_COVERS)
    t = MP4(book).tags
    assert "\xa9mvn" not in t and "\xa9mvi" not in t
    assert "-movement" in changed and "-movement-number" in changed


@needs_ffmpeg
@pytest.mark.parametrize("seq, legacy", [("1.5", 1), ("0.5", 0)])
@pytest.mark.parametrize("still_in_series", [True, False])
def test_legacy_fractional_trkn_is_removed_without_force(book, seq, legacy, still_in_series):
    # Older stacks wrote trkn = int(float(sequence)), so "1.5" became (1, 0).
    _edit(
        book,
        **{
            "trkn": [(legacy, 0)],
            "\xa9grp": [f"Redwall #{seq}"],
            f"----:{FF}:SERIES": [MP4FreeForm(b"Redwall")],
            f"----:{FF}:SERIES-PART": [MP4FreeForm(seq.encode())],
        },
    )
    series = [{"title": "Redwall", "sequence": seq}] if still_in_series else []
    changed = tagger.stamp(book, dict(ITEM, series=series), NO_COVERS)
    t = MP4(book).tags
    assert "trkn" not in t and "-tracknum" in changed
    if still_in_series:
        assert t["\xa9grp"] == [f"Redwall #{seq}"] and _ff(book, "SERIES-PART") == seq
    else:
        assert "\xa9grp" not in t and _ff(book, "SERIES-PART") is None


@needs_ffmpeg
def test_a_hand_set_trkn_beside_a_fractional_part_is_kept(book):
    _edit(book, **{"trkn": [(7, 0)], f"----:{FF}:SERIES-PART": [MP4FreeForm(b"1.5")]})
    tagger.stamp(book, dict(ITEM, series=[]), NO_COVERS)
    assert MP4(book).tags["trkn"] == [(7, 0)]


@needs_ffmpeg
def test_an_empty_title_tag_does_not_blank_the_album(book):
    _edit(book, **{"\xa9nam": [""]})
    tagger.stamp(book, ITEM, NO_COVERS)
    assert MP4(book).tags["\xa9alb"] == ["Mossflower"]


# --- 7. date precedence ---------------------------------------------------------


@needs_ffmpeg
def test_date_follows_the_sidecar_precedence(book):
    tagger.stamp(book, ITEM, NO_COVERS)
    assert MP4(book).tags["\xa9day"] == ["2004-10-29"]  # release_date beats publication_datetime


# --- 9. RATING -> AUDIBLE_RATING ----------------------------------------------


@needs_ffmpeg
def test_legacy_rating_is_replaced_and_rtng_kept(book):
    _edit(
        book,
        **{f"----:{FF}:ASIN": [MP4FreeForm(b"B002V8MHS2")], f"----:{FF}:RATING": [MP4FreeForm(b"4.7")], "rtng": [0]},
    )
    changed = tagger.stamp(book, ITEM, NO_COVERS)
    t = MP4(book).tags
    assert f"----:{FF}:RATING" not in t and "-rating" in changed
    assert _ff(book, "AUDIBLE_RATING") == "4.8"
    assert t["rtng"] == [0]


@needs_ffmpeg
def test_a_rating_stacks_did_not_write_is_left_alone(book):
    _edit(book, **{f"----:{FF}:RATING": [MP4FreeForm(b"80")]})  # e.g. another tool's 0-100 scale
    tagger.stamp(book, ITEM, NO_COVERS)
    assert _ff(book, "RATING") == "80"
