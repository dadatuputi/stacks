import shutil
import subprocess

import pytest
from mutagen.mp4 import MP4

from stacks import tagger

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


@pytest.fixture
def book(tmp_path):
    path = tmp_path / "book.m4b"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono",
         "-t", "1", "-c:a", "aac", "-f", "mp4", str(path)],
        check=True,
    )
    return path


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
