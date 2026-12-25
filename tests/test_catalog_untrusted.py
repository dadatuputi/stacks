import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.mp4 import MP4

from stacks import absmeta, api, catalog


@pytest.mark.parametrize(
    "authors, expected",
    [
        ([{"asin": "B0AUTHOR01"}], "Unknown"),
        ([{"name": None}, {"name": "Second Author"}], "Second Author"),
        (["Plain Name"], "Plain Name"),  # a flat string is a name, as in absmeta.names
        ([5, ["x"]], "Unknown"),
        ("Ann", "Unknown"),  # not a list: never its characters
        ([], "Unknown"),
        (None, "Unknown"),
    ],
)
def test_author_of_tolerates_entries_without_a_name(authors, expected):
    item = {"asin": "B0AUTHOR02", "title": "T", "authors": authors}
    assert catalog.author_of(item) == expected
    catalog.label_for(item)  # and the picker label no longer raises
    catalog.search_items([item], "t")


def test_year_uses_the_same_precedence_as_the_abs_sidecar():
    item = {"release_date": "2004-10-29", "issue_date": "2003-01-01", "publication_datetime": "1988-01-01T00:00:00Z"}
    assert catalog.year_of(item) == "2004"
    assert catalog.year_of(item) == absmeta.build_metadata(item)["publishedYear"]
    assert catalog.year_of({"issue_date": "2003-01-01", "publication_datetime": "1988-01-01"}) == "2003"
    assert catalog.year_of({"release_date": ["2004"]}) == ""  # not a string: ignored, no crash


# review stacks-round1 #2: one malformed library item, from the API or an
# edited cache file, crashed organize, download, enrich and tagging whole.
# Each item goes through api.valid_items (what every load does), then
# through every reader of library items.
HOSTILE = [
    {"authors": [{"asin": "X"}], "narrators": [{"asin": "Y"}]},
    {"authors": ["Plain"], "narrators": ["Reader"], "series": ["Redwall"]},
    {"authors": "Ann", "narrators": 7, "series": "Redwall"},
    {"authors": [5, None, ["x"]], "series": [{"sequence": "2"}, 3, {"title": 4}]},
    {"series": [{"title": "Redwall", "sequence": 2}], "title": 12, "subtitle": ["x"]},
    {"series": [{"title": "Redwall", "sequence": {"x": 1}}]},
    {"runtime_length_min": "600"},
    {"runtime_length_min": float("nan")},
    {"runtime_length_min": True},
    {"product_images": {"500": None, "²": "https://x.invalid/a.jpg", "252": 7}},
    {"product_images": ["https://x.invalid/a.jpg"]},
    {"rating": "5"},
    {"rating": {"overall_distribution": "5"}},
    {"editorial_reviews": [None, 5]},
    {"editorial_reviews": "great"},
    {"category_ladders": [{"ladder": 5}, "x"]},
    {"publisher_summary": {"x": 1}, "release_date": 2004, "language": None, "format_type": 1},
]


def _hostile_items():
    raw = [
        dict(h, asin=f"B0000000{i:02d}", **({} if "title" in h else {"title": "Same Title Here For All"}))
        for i, h in enumerate(HOSTILE)
    ]
    items = api.valid_items(raw)
    assert [i["asin"] for i in items] == [r["asin"] for r in raw]  # cleaned, never dropped
    return items


def test_hostile_items_are_cleaned_at_load():
    items = {i["asin"]: i for i in _hostile_items()}
    assert items["B000000001"]["authors"] == [{"name": "Plain"}]
    assert items["B000000001"]["series"] == [{"title": "Redwall"}]
    assert items["B000000002"]["authors"] == [] and items["B000000002"]["series"] == []
    assert items["B000000004"]["series"] == [{"title": "Redwall", "sequence": "2"}]
    assert "title" not in items["B000000004"]
    assert items["B000000005"]["series"] == [{"title": "Redwall"}]
    assert "runtime_length_min" not in items["B000000006"]
    assert items["B000000009"]["product_images"] == {}
    assert "rating" not in items["B000000012"]
    assert "release_date" not in items["B000000016"]


@pytest.mark.parametrize("seq", [float("nan"), float("inf"), float("-inf")])
def test_a_series_sequence_that_is_not_finite_is_dropped(seq):
    (item,) = api.valid_items([{"asin": "B000000001", "series": [{"title": "Redwall", "sequence": seq}]}])
    assert item["series"] == [{"title": "Redwall"}]
    assert absmeta.series_labels(item) == ["Redwall"]


def test_cleaning_and_the_series_reader_agree_on_the_title_key():
    # Audible names a series by "title"; an entry with only "name" is
    # dropped at load and ignored by the reader alike
    raw = {"asin": "B000000001", "series": [{"name": "Redwall", "sequence": "2"}]}
    assert api.clean_item(raw)["series"] == []
    assert absmeta.series(raw) == []


def test_hostile_items_never_crash_a_batch(tmp_path):
    from stacks import downloader, matcher, organizer, tagger

    items = _hostile_items()
    by_asin, by_title = matcher.build_index(items)
    files = {tmp_path / f"{i['asin']}.m4b": i["asin"] for i in items}

    entries = organizer.plan(by_asin, files, {})
    assert {e.author for e in entries} == {"Unknown Author", "Plain"}
    organizer.suggest_aliases(items)
    assert len(set(downloader.dest_filenames(items).values())) == len(items)
    matcher.match_tokens("same title here for all", 600.0, by_title)
    matcher.match_prefix("same title here for all", 600.0, by_title)
    for it in items:
        tagger._cover_candidates(it, 2400)
        tagger._pick_series(it)
        absmeta.build_metadata(it)
        catalog.label_for(it)
        catalog.table_row(it)


@pytest.mark.parametrize(
    "authors, series, author, label",
    [
        ([{"asin": "X"}], None, "Unknown", ""),
        (["Plain"], ["Redwall"], "Plain", "Redwall"),
        ("Ann", "Redwall", "Unknown", ""),  # not lists: never their characters
        ([5, None, ["x"]], [{"sequence": "2"}, 3], "Unknown", ""),
        (None, [{"title": "Redwall", "sequence": 2}], "Unknown", "Redwall #2"),
        (None, [{"title": "Redwall", "sequence": {"x": 1}}], "Unknown", "Redwall"),
    ],
)
def test_readers_take_hostile_shapes_even_without_cleaning(authors, series, author, label):
    # the one author and one series reader, for any caller handed a raw item
    from stacks import downloader, organizer

    item = {"asin": "B000000001", "title": "T", "authors": authors, "series": series}
    assert catalog.author_of(item) == author
    assert catalog.series_of(item) == label
    assert absmeta.series_labels(item) == ([label] if label else [])
    (entry,) = organizer.plan({"B000000001": item}, {Path("x.m4b"): "B000000001"}, {})
    folder_author = "Unknown Author" if author == "Unknown" else author
    assert entry.author == folder_author
    assert organizer.suggest_aliases([item]) == {}
    assert downloader.dest_filenames([item]) == {"B000000001": f"{folder_author} - T.m4b"}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_stamp_does_not_raise_on_any_cleaned_hostile_item(tmp_path):
    from stacks import tagger

    book = tmp_path / "book.m4b"
    subprocess.run(
        [
            *("ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono", "-t", "1"),
            *("-c:a", "aac", "-f", "mp4", str(book)),
        ],
        check=True,
    )
    for it in _hostile_items():
        tagger.stamp(book, it, tagger.TagOptions(covers=False, force=True))
    assert MP4(book).tags["\xa9nam"] == ["Same Title Here For All"]
