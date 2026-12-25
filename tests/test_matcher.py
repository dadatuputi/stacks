from pathlib import Path

import pytest

from stacks import matcher
from stacks.matcher import build_index, match, match_prefix


def _item(asin, title, subtitle=None, runtime=None):
    d = {"asin": asin, "title": title, "runtime_length_min": runtime}
    if subtitle:
        d["subtitle"] = subtitle
    return d


LIBRARY = [
    _item("B000000001", "Dracula", runtime=600),
    _item("B000000002", "The Hobbit", subtitle="An Unexpected Journey", runtime=650),
    _item("B000000003", "The Life-Changing Magic of Tidying Up", runtime=240),
    _item("B000000004", "The Life-Changing Magic of Tidying Up", runtime=260),  # duplicate title, diff edition
]


def test_build_index_by_asin_and_title():
    by_asin, by_title = build_index(LIBRARY)
    assert by_asin["B000000001"]["title"] == "Dracula"
    assert len(by_title["dracula"]) == 1


def test_match_by_asin_tag():
    by_asin, by_title = build_index(LIBRARY)
    tags = {"----:com.apple.iTunes:ASIN": [b"B000000001"]}
    result = match(__import__("pathlib").Path("whatever.m4b"), tags, None, by_asin, by_title)
    assert result.item["asin"] == "B000000001"
    assert result.how == "asin-tag"


def test_an_asin_tag_not_in_the_library_is_not_matched_by_title():
    """It fell through to title matching, and enrich then rewrote the tag."""
    by_asin, by_title = build_index(LIBRARY)
    tags = {"----:com.apple.iTunes:ASIN": [b"B0OTHER001"], "\xa9nam": ["Dracula"]}
    result = match(Path("Dracula_B000000001.m4b"), tags, 600, by_asin, by_title)
    assert result.item is None
    assert result.how == "ASIN tag B0OTHER001 not in library (run `stacks library sync` if you bought it recently)"


def test_match_by_unambiguous_title():
    by_asin, by_title = build_index(LIBRARY)
    tags = {"\xa9nam": ["Dracula"]}
    result = match(__import__("pathlib").Path("dracula.m4b"), tags, None, by_asin, by_title)
    assert result.item["asin"] == "B000000001"
    assert result.how == "title"


def test_match_ambiguous_title_resolved_by_duration():
    by_asin, by_title = build_index(LIBRARY)
    tags = {"\xa9nam": ["The Life-Changing Magic of Tidying Up"]}
    result = match(__import__("pathlib").Path("f.m4b"), tags, 241, by_asin, by_title)
    assert result.item["asin"] == "B000000003"
    assert result.how == "title+duration"


def test_match_ambiguous_title_without_duration_fails_safe():
    by_asin, by_title = build_index(LIBRARY)
    tags = {"\xa9nam": ["The Life-Changing Magic of Tidying Up"]}
    result = match(__import__("pathlib").Path("f.m4b"), tags, None, by_asin, by_title)
    assert result.item is None
    assert "ambiguous" in result.how


def test_match_prefix_requires_duration_agreement():
    _by_asin, by_title = build_index(LIBRARY)
    # "The Hobbit" is a prefix of "The Hobbit: An Unexpected Journey"
    hit = match_prefix("The Hobbit", 651, by_title)
    assert hit.item["asin"] == "B000000002"
    miss = match_prefix("The Hobbit", 10, by_title)  # wildly wrong runtime
    assert miss.item is None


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
