import os
import shutil
import subprocess

import pytest
from conftest import needs_symlinks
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
            *args,
            "-f",
            "mp4",
            str(path),
        ],
        check=True,
    )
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
    item = {
        "asin": "B000000001",
        "title": "T",
        "subtitle": "Sub",
        "authors": [{"name": "A"}],
        "series": [{"title": "Foo", "sequence": "3"}],
    }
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
    assert "-subtitle" in tagger.stamp(
        book, dict(item, series=[], subtitle=None), tagger.TagOptions(covers=False, force=True)
    )
    assert f"----:{FF}:SUBTITLE" not in MP4(book).tags
    assert "-tracknum" in changed and "-series" in changed
    assert tagger.stamp(book, dict(item, series=[], subtitle=None), opts) == []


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
    item = {"asin": "B000000001", "title": "T", "authors": [{"name": "A"}]}

    tagger.stamp(book, item, tagger.TagOptions())
    assert bytes(MP4(book).tags["covr"][0]) == old
    tagger.stamp(book, item, tagger.TagOptions(force_covers=True))
    assert bytes(MP4(book).tags["covr"][0]) == new


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_force_keeps_a_larger_custom_cover(tmp_path, monkeypatch, png):
    book = tmp_path / "b.m4b"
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
    custom, audible = png(3000, 0), png(2400, 255)
    f = MP4(book)
    if f.tags is None:
        f.add_tags()
    f.tags["covr"] = [MP4Cover(custom, imageformat=MP4Cover.FORMAT_PNG)]
    f.save()
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: (audible, (2400, 2400, MP4Cover.FORMAT_PNG)))
    item = {"asin": "B000000001", "title": "T", "authors": [{"name": "A"}]}

    changed = tagger.stamp(book, item, tagger.TagOptions(force=True))
    assert bytes(MP4(book).tags["covr"][0]) == custom
    assert any(c.startswith("cover-kept") for c in changed)
    tagger.stamp(book, item, tagger.TagOptions(force_covers=True))
    assert bytes(MP4(book).tags["covr"][0]) == audible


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
def test_an_asin_not_in_the_library_is_refused_but_stamp_still_replaces_it(book):
    # A title match would overwrite the file's own identity (another
    # account, region or edition), so the matcher refuses it ...
    _edit(book, **{"\xa9nam": ["Mossflower"], f"----:{FF}:ASIN": [MP4FreeForm(b"B0STALE000")]})
    by_asin, by_title = build_index([GENRE_ITEM])
    result = matcher.match_file(book, by_asin, by_title)
    assert (
        result.item is None
        and result.how == "ASIN tag B0STALE000 not in library (run `stacks library sync` if you bought it recently)"
    )

    # ... and stamping a book chosen on purpose still writes its ASIN.
    changed = tagger.stamp(book, GENRE_ITEM, NO_COVERS)
    assert _ff(book, "ASIN") == GENRE_ITEM["asin"] and "asin" in changed


@needs_ffmpeg
@pytest.mark.parametrize("title", ["The Long Book Of Many Things Volume", "Many Things The Long Book Of"])
def test_a_foreign_asin_tag_is_refused_by_the_prefix_and_token_fallbacks_too(tmp_path, title):
    """A plain file name (no ``_ASIN``) used to let match_file retry the
    refused file by title prefix or tokens, and enrich then overwrote the
    file's own ASIN with the library's."""
    from stacks import ops

    book = _ffmpeg_book(tmp_path / "Some Book.m4b")
    _edit(book, **{"\xa9nam": [title], f"----:{FF}:ASIN": [MP4FreeForm(b"B0OTHER001")]})
    library = [{"asin": "B0LIBRARY1", "title": "The Long Book Of Many Things", "runtime_length_min": 1}]
    refused = "ASIN tag B0OTHER001 not in library (run `stacks library sync` if you bought it recently)"

    by_asin, by_title = build_index(library)
    result = matcher.match_file(book, by_asin, by_title)
    assert result.item is None and result.how == refused

    rows = ops.enrich([book], library, NO_COVERS).rows
    assert [(r.item, r.how) for r in rows] == [(None, refused)]
    assert _ff(book, "ASIN") == "B0OTHER001"


@needs_ffmpeg
def test_hand_set_grouping_and_movement_are_kept_without_force(book):
    _edit(
        book,
        **{
            "\xa9grp": ["Favourites"],
            "\xa9mvn": ["Box Set"],
            "\xa9mvi": [4],
            "trkn": [(1, 1)],
            f"----:{FF}:SERIES": [MP4FreeForm(b"My Shelf")],
        },
    )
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


@needs_symlinks
def test_stamp_refuses_a_symlink(tmp_path, book):
    """A link in a shared library folder could point at any file the user
    can write; stamping it retagged that file as the book."""
    link = tmp_path / "link.m4b"
    link.symlink_to(book)
    with pytest.raises(ValueError, match="symlink, not followed"):
        tagger.stamp(link, ITEM, NO_COVERS)
    assert _ff(book, "ASIN") is None


@needs_symlinks
def test_stamp_does_not_write_through_a_link_swapped_in_during_the_cover_fetch(tmp_path, book, monkeypatch):
    victim = _ffmpeg_book(tmp_path / "mine.m4b", "title=My Own Book")

    def swap(item, want):
        # what another writer of the folder can do while the cover downloads
        os.replace(book, tmp_path / "moved.m4b")
        book.symlink_to(victim)

    monkeypatch.setattr(tagger, "_best_cover", swap)
    with pytest.raises(ValueError, match="symlink, not followed"):
        tagger.stamp(book, ITEM, tagger.TagOptions())
    t = MP4(victim).tags
    assert t["\xa9nam"] == ["My Own Book"] and _ff(victim, "ASIN") is None


def test_stamp_refuses_a_file_replaced_during_the_cover_fetch(tmp_path, book, monkeypatch):
    other = _ffmpeg_book(tmp_path / "other.m4b", "title=Other")

    def replace(item, want):
        os.replace(other, book)

    monkeypatch.setattr(tagger, "_best_cover", replace)
    with pytest.raises(ValueError, match="replaced while it was being tagged"):
        tagger.stamp(book, ITEM, tagger.TagOptions())
    assert MP4(book).tags["\xa9nam"] == ["Other"] and _ff(book, "ASIN") is None


def test_stamp_reads_a_read_only_file_that_needs_no_change(book):
    tagger.stamp(book, ITEM, NO_COVERS)
    book.chmod(0o444)
    assert tagger.stamp(book, ITEM, NO_COVERS) == []
