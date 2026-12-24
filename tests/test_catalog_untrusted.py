import pytest

from stacks import absmeta, catalog


@pytest.mark.parametrize(
    "authors, expected",
    [
        ([{"asin": "B0AUTHOR01"}], "Unknown"),
        ([{"name": None}, {"name": "Second Author"}], "Second Author"),
        (["not a dict"], "Unknown"),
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
