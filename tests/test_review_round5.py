"""Follow-ups to the tagger/matcher review: download-path force, owned ASIN,
hand-set series atoms, album/title agreement, runtime tolerance."""

import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.mp4 import MP4, MP4FreeForm

from stacks import downloader, interactive, matcher, tagger
from stacks.matcher import build_index, match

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
    "release_date": "2004-10-29",
    "category_ladders": [{"ladder": [{"name": "Children's Audiobooks"}, {"name": "Fantasy"}]}],
}
STANDALONE = dict(ITEM, series=[])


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
    values = MP4(path).tags.get(f"----:{FF}:{key}")
    return bytes(values[0]).decode() if values else None


def _edit(path, **tags):
    f = MP4(path)
    for k, v in tags.items():
        f.tags[k] = v
    f.save()


# --- 1. the download path stamps with force -----------------------------------


@needs_ffmpeg
def test_download_path_overwrites_tags_ffmpeg_copied(tmp_path, monkeypatch):
    # what ffmpeg copies from the Audible container into a fresh download
    path = _ffmpeg_book(
        tmp_path / "Brian Jacques - Mossflower.m4b", "date=2017", "genre=Audiobook", "comment=container comment"
    )

    def fake_download_many(auth, client, items, dest, *, on_task_done, **kw):
        on_task_done(downloader.DownloadResult(asin=ITEM["asin"], title=ITEM["title"], path=path, ok=True))

    monkeypatch.setattr(interactive.downloader, "download_many", fake_download_many)
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: None)
    interactive.run_downloads(None, None, [ITEM], tmp_path, "high", 1, True, False, False, skip_existing=False)

    t = MP4(path).tags
    assert t["\xa9day"] == ["2004-10-29"]
    assert t["\xa9gen"] == ["Children's Audiobooks / Fantasy"]


@needs_ffmpeg
def test_download_path_keeps_user_tags_on_a_file_already_on_disk(tmp_path, monkeypatch):
    # "already downloaded": the user may have edited these tags since
    path = _ffmpeg_book(tmp_path / "Brian Jacques - Mossflower.m4b", "date=1986", "genre=My Shelf")

    def fake_download_many(auth, client, items, dest, *, on_task_done, **kw):
        on_task_done(
            downloader.DownloadResult(
                asin=ITEM["asin"], title=ITEM["title"], path=path, ok=True, error="already downloaded", existing=True
            )
        )

    monkeypatch.setattr(interactive.downloader, "download_many", fake_download_many)
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: None)
    interactive.run_downloads(None, None, [ITEM], tmp_path, "high", 1, True, False, False, skip_existing=False)

    t = MP4(path).tags
    assert t["\xa9day"] == ["1986"] and t["\xa9gen"] == ["My Shelf"]  # not forced over
    assert _ff(path, "ASIN") == ITEM["asin"]  # still stamped where empty


# --- 2. a stale ASIN is corrected ---------------------------------------------


@needs_ffmpeg
def test_stale_asin_matched_by_title_is_corrected(book):
    _edit(book, **{"\xa9nam": ["Mossflower"], f"----:{FF}:ASIN": [MP4FreeForm(b"B0STALE000")]})
    by_asin, by_title = build_index([ITEM])
    result = matcher.match_file(book, by_asin, by_title)
    assert result.how == "title" and result.item is ITEM

    changed = tagger.stamp(book, result.item, NO_COVERS)
    assert _ff(book, "ASIN") == ITEM["asin"] and "asin" in changed


# --- 3. hand-set series atoms survive a book leaving its series ---------------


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
    tagger.stamp(book, ITEM, NO_COVERS)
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


# --- 4. album follows the title that ends up in the file ----------------------


@needs_ffmpeg
def test_album_follows_a_kept_hand_edited_title(book):
    tagger.stamp(book, ITEM, NO_COVERS)
    _edit(book, **{"\xa9nam": ["My Title"]})
    tagger.stamp(book, dict(ITEM, title="Mossflower (Retitled)"), NO_COVERS)
    t = MP4(book).tags
    assert t["\xa9nam"] == ["My Title"] and t["\xa9alb"] == ["My Title"]

    tagger.stamp(book, dict(ITEM, title="Mossflower (Retitled)"), FORCE)
    t = MP4(book).tags
    assert t["\xa9nam"] == ["Mossflower (Retitled)"] and t["\xa9alb"] == ["Mossflower (Retitled)"]


# --- 5./6. runtime tolerance --------------------------------------------------


def _ambiguous(runtimes, minutes):
    items = [{"asin": f"B0EDITION{i}", "title": "Dracula", "runtime_length_min": rt} for i, rt in enumerate(runtimes)]
    by_asin, by_title = build_index(items)
    return match(Path("x.m4b"), {"\xa9nam": ["Dracula"]}, minutes, by_asin, by_title)


def test_ambiguous_title_uses_the_proportional_tolerance():
    # 900 min vs 940 min is 4.3%: over 3 min but within 5%
    r = _ambiguous([120, 940], 900)
    assert r.how == "title+duration" and r.item["asin"] == "B0EDITION1"


@pytest.mark.parametrize("rt", [0, None])
def test_ambiguous_title_ignores_an_edition_without_a_runtime(rt):
    r = _ambiguous([rt, 600], 601)
    assert r.how == "title+duration" and r.item["asin"] == "B0EDITION1"
    assert _ambiguous([rt, rt], 601).item is None


@pytest.mark.parametrize("rt", [0, None])
def test_unique_title_with_no_library_runtime_still_matches(rt):
    by_asin, by_title = build_index([{"asin": "B0NORUNTIM", "title": "Dracula", "runtime_length_min": rt}])
    r = match(Path("x.m4b"), {"\xa9nam": ["Dracula"]}, 600, by_asin, by_title)
    assert r.how == "title" and r.item["asin"] == "B0NORUNTIM"


@pytest.mark.parametrize("info", [object(), type("I", (), {"length": 0})(), type("I", (), {"length": None})()])
def test_file_without_a_readable_length_matches_by_title(tmp_path, monkeypatch, info):
    f = tmp_path / "book.m4b"
    f.write_bytes(b"")

    class Fake:
        tags = {"\xa9nam": ["The Count of Monte Cristo"]}  # noqa: RUF012 - a read-only fake

    Fake.info = info
    monkeypatch.setattr(matcher, "MP4", lambda p: Fake)
    assert matcher.duration_minutes(Fake) is None
    by_asin, by_title = build_index(
        [{"asin": "B0UNABRIDG", "title": "The Count of Monte Cristo", "runtime_length_min": 1260}]
    )
    r = matcher.match_file(f, by_asin, by_title)
    assert r.how == "title" and r.item["asin"] == "B0UNABRIDG"


@pytest.mark.parametrize(
    "lib, file, agree",
    [
        (1260, 1200, True),
        (1260, 1190, False),
        (20, 23, True),
        (20, 23.5, False),
        (0, 0.5, False),
        (None, 10, False),
        (True, 1, False),
    ],
)
def test_runtimes_agree(lib, file, agree):
    assert matcher.runtimes_agree(lib, file) is agree
