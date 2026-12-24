import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

from stacks import matcher, tagger
from stacks.matcher import build_index
from stacks.tagger import FF


pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")

ITEM = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}, {"name": "Full Cast"}],
    "series": [{"title": "Redwall", "sequence": "2"}],
    "publisher_name": "Recorded Books",
    "release_date": "2004-10-29",
    "language": "english",
    "format_type": "unabridged",
}
NO_COVERS = tagger.TagOptions(covers=False)


def _ffmpeg_book(path, *metadata):
    args = []
    for m in metadata:
        args += ["-metadata", m]
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono",
                    "-t", "1", "-c:a", "aac", *args, "-f", "mp4", str(path)], check=True)
    return path


@pytest.fixture
def book(tmp_path):
    return _ffmpeg_book(tmp_path / "book.m4b")


def _ff(path, key):
    values = MP4(path).tags.get(f"----:{tagger.FF}:{key}")
    return bytes(values[0]).decode() if values else None


def test_stamp_writes_and_is_idempotent(book):
    changed = tagger.stamp(book, ITEM, NO_COVERS)
    assert "title" in changed and "asin" in changed
    assert MP4(book).tags["\xa9nam"] == ["Mossflower"]
    assert _ff(book, "SERIES") == "Redwall"

    assert tagger.stamp(book, ITEM, NO_COVERS) == []


def test_freeform_only_change_is_saved(book):
    tagger.stamp(book, ITEM, NO_COVERS)
    moved = dict(ITEM, publisher_name="Listening Library", language="English (UK)")

    # Without --force a re-run keeps values already there (they may be the
    # user's own edits); --force updates them.
    assert tagger.stamp(book, moved, NO_COVERS) == []
    assert _ff(book, "PUBLISHER") == "Recorded Books"

    changed = tagger.stamp(book, moved, tagger.TagOptions(covers=False, force=True))

    # Only freeform atoms differ; before, nothing was reported and the file
    # was never saved, so re-enriching could not update them.
    assert changed == ["publisher", "language"]
    assert _ff(book, "PUBLISHER") == "Listening Library"
    assert _ff(book, "LANGUAGE") == "English (UK)"


def test_dry_run_reports_without_saving(book):
    changed = tagger.stamp(book, ITEM, tagger.TagOptions(covers=False, dry_run=True))
    assert "asin" in changed
    assert _ff(book, "ASIN") is None


def _set_ff(path, key, value):
    f = MP4(path)
    if f.tags is None:
        f.add_tags()
    f.tags[f"----:{tagger.FF}:{key}"] = [tagger.MP4FreeForm(value.encode())]
    f.save()


def test_purchase_date_is_never_written(book):
    tagger.stamp(book, {**ITEM, "purchase_date": "2020-01-01T00:00:00Z", "sku": "BK_RECO_000123"}, NO_COVERS)
    assert _ff(book, "PURCHASE_DATE") is None
    assert _ff(book, "SKU") == "BK_RECO_000123"  # catalog id of the edition: product data


def test_purchase_date_stacks_wrote_is_removed(book):
    _set_ff(book, "ASIN", ITEM["asin"])
    _set_ff(book, "PURCHASE_DATE", "2020-01-01")
    changed = tagger.stamp(book, ITEM, NO_COVERS)
    assert _ff(book, "PURCHASE_DATE") is None and "-purchase-date" in changed


def test_purchase_date_on_a_file_stacks_never_stamped_is_kept(book):
    _set_ff(book, "PURCHASE_DATE", "2020-01-01")
    tagger.stamp(book, ITEM, NO_COVERS)
    assert _ff(book, "PURCHASE_DATE") == "2020-01-01"


def test_purchase_date_removal_respects_dry_run(book):
    _set_ff(book, "ASIN", ITEM["asin"])
    _set_ff(book, "PURCHASE_DATE", "2020-01-01")
    changed = tagger.stamp(book, ITEM, tagger.TagOptions(covers=False, dry_run=True))
    assert "-purchase-date" in changed and _ff(book, "PURCHASE_DATE") == "2020-01-01"


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


@needs_ffmpeg
def test_leaving_a_series_clears_its_atoms(tmp_path):
    book = tmp_path / "b.m4b"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono",
                    "-t", "1", "-c:a", "aac", "-f", "mp4", str(book)], check=True)
    item = {"asin": "B000000001", "title": "T", "subtitle": "Sub", "authors": [{"name": "A"}],
            "series": [{"title": "Foo", "sequence": "3"}]}
    opts = tagger.TagOptions(covers=False)
    tagger.stamp(book, item, opts)
    t = MP4(book).tags
    assert t["trkn"] == [(3, 0)] and f"----:{FF}:SERIES" in t and f"----:{FF}:SUBTITLE" in t

    changed = tagger.stamp(book, dict(item, series=[], subtitle=None), opts)
    t = MP4(book).tags
    for key in ("trkn", "\xa9grp", f"----:{FF}:SERIES", f"----:{FF}:SERIES-PART"):
        assert key not in t, key
    # the subtitle is not a series atom: without --force it may be the user's
    assert f"----:{FF}:SUBTITLE" in t
    assert "-subtitle" in tagger.stamp(book, dict(item, series=[], subtitle=None), tagger.TagOptions(covers=False, force=True))
    assert f"----:{FF}:SUBTITLE" not in MP4(book).tags
    assert "-tracknum" in changed and "-series" in changed
    assert tagger.stamp(book, dict(item, series=[], subtitle=None), opts) == []


def _m4b(path):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono",
                    "-t", "1", "-c:a", "aac", "-f", "mp4", str(path)], check=True)
    return path


@needs_ffmpeg
def test_force_covers_replaces_a_same_size_cover(tmp_path, monkeypatch):
    book = _m4b(tmp_path / "b.m4b")
    png = lambda colour: (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + (100).to_bytes(4, "big") * 2 + colour)
    f = MP4(book)
    if f.tags is None:
        f.add_tags()
    f.tags["covr"] = [MP4Cover(png(b"old"), imageformat=MP4Cover.FORMAT_PNG)]
    f.save()
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: (png(b"new"), (100, 100)))
    item = {"asin": "B000000001", "title": "T", "authors": [{"name": "A"}]}

    tagger.stamp(book, item, tagger.TagOptions())
    assert bytes(MP4(book).tags["covr"][0]).endswith(b"old")
    tagger.stamp(book, item, tagger.TagOptions(force_covers=True))
    assert bytes(MP4(book).tags["covr"][0]).endswith(b"new")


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
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: (png(2400, b"audible"), (2400, 2400)))
    item = {"asin": "B000000001", "title": "T", "authors": [{"name": "A"}]}

    changed = tagger.stamp(book, item, tagger.TagOptions(force=True))
    assert bytes(MP4(book).tags["covr"][0]).endswith(b"custom")
    assert any(c.startswith("cover-kept") for c in changed)
    tagger.stamp(book, item, tagger.TagOptions(force_covers=True))
    assert bytes(MP4(book).tags["covr"][0]).endswith(b"audible")




FORCE = tagger.TagOptions(covers=False, force=True)


GENRE_ITEM = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "series": [{"title": "Redwall", "sequence": "2"}],
    "release_date": "2004-10-29",
    "category_ladders": [{"ladder": [{"name": "Children's Audiobooks"}, {"name": "Fantasy"}]}],
}


STANDALONE = dict(GENRE_ITEM, series=[])


def _edit(path, **tags):
    f = MP4(path)
    for k, v in tags.items():
        f.tags[k] = v
    f.save()


@needs_ffmpeg
def test_stale_asin_matched_by_title_is_corrected(book):
    _edit(book, **{"\xa9nam": ["Mossflower"], f"----:{FF}:ASIN": [MP4FreeForm(b"B0STALE000")]})
    by_asin, by_title = build_index([GENRE_ITEM])
    result = matcher.match_file(book, by_asin, by_title)
    assert result.how == "title" and result.item is GENRE_ITEM

    changed = tagger.stamp(book, result.item, NO_COVERS)
    assert _ff(book, "ASIN") == GENRE_ITEM["asin"] and "asin" in changed


@needs_ffmpeg
def test_hand_set_grouping_and_movement_are_kept_without_force(book):
    _edit(book, **{"\xa9grp": ["Favourites"], "\xa9mvn": ["Box Set"], "\xa9mvi": [4], "trkn": [(1, 1)],
                   f"----:{FF}:SERIES": [MP4FreeForm(b"My Shelf")]})
    tagger.stamp(book, STANDALONE, NO_COVERS)
    t = MP4(book).tags
    assert t["\xa9grp"] == ["Favourites"]
    assert t["\xa9mvn"] == ["Box Set"] and t["\xa9mvi"] == [4]
    assert t["trkn"] == [(1, 1)]
    assert _ff(book, "SERIES") == "My Shelf"

    tagger.stamp(book, STANDALONE, FORCE)
    t = MP4(book).tags
    for key in ("\xa9grp", "\xa9mvn", "\xa9mvi", "trkn", f"----:{FF}:SERIES"):
        assert key not in t, key


@needs_ffmpeg
def test_stacks_series_atoms_are_removed_without_force(book):
    tagger.stamp(book, GENRE_ITEM, NO_COVERS)
    changed = tagger.stamp(book, STANDALONE, NO_COVERS)
    t = MP4(book).tags
    for key in ("\xa9grp", "\xa9mvn", "\xa9mvi", "trkn", f"----:{FF}:SERIES", f"----:{FF}:SERIES-PART"):
        assert key not in t, key
    assert "-grouping" in changed


@needs_ffmpeg
@pytest.mark.parametrize("grouping", ["Redwall #2", "Some Series #1.5", "Redwall"])
def test_grouping_in_a_stacks_form_is_removed_without_force(book, grouping):
    _edit(book, **{"\xa9grp": [grouping], f"----:{FF}:SERIES": [MP4FreeForm(b"Redwall")]})
    tagger.stamp(book, STANDALONE, NO_COVERS)
    assert "\xa9grp" not in MP4(book).tags


@needs_ffmpeg
def test_album_follows_a_kept_hand_edited_title(book):
    tagger.stamp(book, GENRE_ITEM, NO_COVERS)
    _edit(book, **{"\xa9nam": ["My Title"]})
    tagger.stamp(book, dict(GENRE_ITEM, title="Mossflower (Retitled)"), NO_COVERS)
    t = MP4(book).tags
    assert t["\xa9nam"] == ["My Title"] and t["\xa9alb"] == ["My Title"]

    tagger.stamp(book, dict(GENRE_ITEM, title="Mossflower (Retitled)"), FORCE)
    t = MP4(book).tags
    assert t["\xa9nam"] == ["Mossflower (Retitled)"] and t["\xa9alb"] == ["Mossflower (Retitled)"]
