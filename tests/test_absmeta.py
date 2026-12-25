import hashlib
import json
from pathlib import Path

import pytest

from stacks import absmeta

MOSSFLOWER = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "subtitle": None,
    "authors": [{"asin": "B000AQ8SQM", "name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}, {"name": "Full Cast"}],
    "series": [{"asin": "B006K1R4B6", "sequence": "2", "title": "Redwall"}],
    "publisher_name": "Recorded Books",
    "release_date": "2004-10-29",
    "publisher_summary": "<p>One autumn evening, Bella of Brockhall &amp; friends...</p>",
    "isbn": "9781440781575",
    "language": "english",
    "is_adult_product": False,
    "format_type": "unabridged",
    "category_ladders": [
        {"ladder": [{"name": "Children's Audiobooks"}, {"name": "Action & Adventure"}, {"name": "Animals"}]},
        {"ladder": [{"name": "Children's Audiobooks"}, {"name": "Literature & Fiction"}]},
    ],
    # noise that must not reach metadata.json
    "runtime_length_min": 430,
    "sku": "BK_RECO_000123",
    "order_id": "D01-1234567-1234567",
    "customer_reviews": [{"rating": 5}],
    "plans": [{"plan_name": "Radio"}],
    "product_images": {"500": "https://example.invalid/cover.jpg"},
}


def test_reference_mapping():
    meta = absmeta.build_metadata(MOSSFLOWER)
    assert meta == {
        "title": "Mossflower",
        "authors": ["Brian Jacques"],
        "narrators": ["Brian Jacques", "Full Cast"],
        "series": ["Redwall #2"],
        "genres": ["Children's Audiobooks"],
        "tags": ["Action & Adventure", "Animals", "Literature & Fiction"],
        "publishedYear": "2004",
        "publishedDate": "2004-10-29",
        "publisher": "Recorded Books",
        "description": "One autumn evening, Bella of Brockhall & friends...",
        "isbn": "9781440781575",
        "asin": "B002V8MHS2",
        "language": "English",
        "explicit": False,
        "abridged": False,
    }


def test_no_key_outside_the_abs_schema():
    meta = absmeta.build_metadata(MOSSFLOWER, chapters=[{"start": 0, "end": 10.5, "title": "Opening Credits"}])
    assert set(meta) <= set(absmeta.ABS_KEYS)


def test_standalone_book_omits_empty_keys():
    # ABS applies an empty narrators/series array over what it read from the
    # audio tags (only authors/genres/tags/chapters are skipped when empty),
    # and skips a null — so neither is ever written.
    meta = absmeta.build_metadata({"asin": "B000000001", "title": "Standalone"})
    assert meta == {"title": "Standalone", "asin": "B000000001"}


def test_non_numeric_sequences_survive():
    for seq in ("1a", "2.5", "0.5"):
        item = {"series": [{"title": "Redwall", "sequence": seq}]}
        assert absmeta.build_metadata(item)["series"] == [f"Redwall #{seq}"]


def test_sequence_dropped_when_it_would_break_parse_series_string():
    # ABS parses with / #([^#\s]+)$/ — a sequence containing whitespace or a
    # second '#' gets swallowed into the series *name*, so drop it instead.
    for seq in ("1 a", "1#a", "vol 2"):
        item = {"series": [{"title": "Redwall", "sequence": seq}]}
        assert absmeta.build_metadata(item)["series"] == ["Redwall"]


def test_multi_author_and_narrator_are_flat_strings():
    item = {
        "authors": [{"name": "A One", "asin": "X"}, {"name": "B Two"}, {"name": "A One"}],
        "narrators": [{"name": "N One"}, {"name": "N Two"}],
    }
    meta = absmeta.build_metadata(item)
    assert meta["authors"] == ["A One", "B Two"]
    assert meta["narrators"] == ["N One", "N Two"]
    assert all(isinstance(v, str) for v in meta["authors"] + meta["narrators"])


def test_description_has_no_markup_or_entities():
    item = {"publisher_summary": "<p>First &amp; foremost.<br>Second &#39;line&#39;.</p><div>Third</div>"}
    desc = absmeta.build_metadata(item)["description"]
    for bad in ("<p>", "<br>", "</div>", "&amp;", "&#39;"):
        assert bad not in desc
    assert "First & foremost." in desc


def test_double_encoded_entities_are_fully_decoded():
    # Audible sometimes ships &amp;amp; (or a whole tag encoded as text); one
    # unescape pass would leave &amp; and <p> behind.
    item = {
        "title": "Cats &amp;amp; Dogs",
        "publisher_summary": "&lt;p&gt;Bella &amp;amp; friends&lt;/p&gt;",
    }
    meta = absmeta.build_metadata(item)
    assert meta["title"] == "Cats & Dogs"
    assert meta["description"] == "Bella & friends"


def test_description_keeps_text_after_an_encoded_less_than():
    # Decoding before parsing used to turn n&lt;m into a tag that swallowed
    # the rest of the summary.
    item = {"publisher_summary": "<p>Learn why n&lt;m here.</p><p>And much more.</p>"}
    assert absmeta.build_metadata(item)["description"] == "Learn why n<m here.\nAnd much more."


def test_description_falls_back_to_merchandising_summary():
    item = {"publisher_summary": "", "merchandising_summary": "<p>Short blurb</p>"}
    assert absmeta.build_metadata(item)["description"] == "Short blurb"


def test_published_year_is_a_four_char_string_from_a_datetime():
    item = {"publication_datetime": "2004-10-29T07:00:00Z"}
    meta = absmeta.build_metadata(item)
    assert meta["publishedYear"] == "2004" and isinstance(meta["publishedYear"], str)
    assert meta["publishedDate"] == "2004-10-29"


def test_abridged_is_mapped_explicitly_never_inferred_from_not_unabridged():
    # original_recording covers lecture series, talks and audio-first works —
    # ~7% of a real library, and none of them are abridgements.
    assert absmeta.build_metadata({"format_type": "abridged"})["abridged"] is True
    assert absmeta.build_metadata({"format_type": "Unabridged"})["abridged"] is False
    assert absmeta.build_metadata({"format_type": "original_recording"})["abridged"] is False
    # an unrecognized format is left null rather than guessed at
    assert "abridged" not in absmeta.build_metadata({"format_type": "audio_drama"})
    assert "abridged" not in absmeta.build_metadata({})
    assert absmeta.build_metadata({"is_adult_product": "true"})["explicit"] is True
    assert "explicit" not in absmeta.build_metadata({"is_adult_product": "nope"})


def test_numeric_isbn_is_coerced_to_string():
    assert absmeta.build_metadata({"isbn": 9781440781575})["isbn"] == "9781440781575"


def test_chapters_from_audible_payload_flattens_and_converts_to_seconds():
    payload = {
        "chapter_info": {
            "chapters": [
                {"start_offset_ms": 0, "length_ms": 14392, "title": "Opening Credits"},
                {
                    "start_offset_ms": 14392,
                    "length_ms": 40586,
                    "title": "Epigraph",
                    "chapters": [{"start_offset_ms": 20000, "length_ms": 1000, "title": "Part One"}],
                },
            ]
        }
    }
    chapters = absmeta.chapters_from_audible(payload)
    assert chapters[0] == {"start": 0.0, "end": 14.392, "title": "Opening Credits"}
    assert chapters[1] == {"start": 14.392, "end": 54.978, "title": "Epigraph"}
    assert chapters[2]["title"] == "Part One"


def test_chapters_are_all_or_nothing():
    good = [{"start": 0, "end": 10, "title": "One"}]
    assert absmeta.clean_chapters(good) == [{"start": 0.0, "end": 10.0, "title": "One"}]
    for bad in (
        [{"start": 0, "end": 10, "title": "One"}, {"start": 10, "end": 20, "title": "  "}],
        [{"start": 0, "end": 10, "title": "One"}, {"start": 10, "end": 5, "title": "Two"}],
        [{"start": 0, "end": 10, "title": "One"}, {"start": "10", "end": 20, "title": "Two"}],
        [],
        None,
    ):
        assert absmeta.clean_chapters(bad) is None


def test_chapters_key_omitted_when_unusable():
    assert "chapters" not in absmeta.build_metadata(MOSSFLOWER)
    assert "chapters" not in absmeta.build_metadata(MOSSFLOWER, chapters=[{"start": 0, "end": 0, "title": "x"}])


def test_write_sidecars_names_the_raw_dump_audible_json(tmp_path: Path):
    written = absmeta.write_sidecars(tmp_path, MOSSFLOWER)
    raw, meta = written.raw, written.metadata
    assert raw.name == "audible.json" and meta.name == "metadata.json"
    assert json.loads(raw.read_text()) == absmeta.product_record(MOSSFLOWER)
    assert json.loads(meta.read_text())["authors"] == ["Brian Jacques"]
    assert "order_id" not in json.loads(meta.read_text())


#: Account data a real library item carries beside the product fields.
ACCOUNT_FIELDS = {
    "order_details": {"order_id": "D01-1234567-1234567", "purchase_date": "2020-01-01"},
    "price": {"list_price": {"base": 24.95, "currency_code": "USD"}},
    "customer_rights": {"is_consumable": True, "is_consumable_offline": True},
    "listening_status": {"is_finished": False, "percent_complete": 41.2, "time_remaining_seconds": 3600},
    "provided_review": {"overall_rating": 2, "title": "my own review"},
    "percent_complete": 41.2,
    "is_finished": False,
    "purchase_date": "2020-01-01T00:00:00Z",
    "library_status": {"date_added": "2020-01-01T00:00:00Z"},
    "order_id": "D01-1234567-1234567",
    "plans": [{"plan_name": "Radio"}],
    "customer_reviews": [{"rating": 5}],
}


def test_account_fields_never_reach_audible_json(tmp_path: Path):
    item = {**MOSSFLOWER, **ACCOUNT_FIELDS}
    raw = absmeta.write_sidecars(tmp_path, item).raw
    written = json.loads(raw.read_text())
    assert set(written) <= set(absmeta.RAW_KEYS)
    assert not set(ACCOUNT_FIELDS) & set(written)
    for value in ("D01-1234567-1234567", "my own review", "24.95", "41.2"):
        assert value not in raw.read_text()
    # nothing build_metadata needs is lost
    assert written["asin"] == MOSSFLOWER["asin"]
    assert absmeta.build_metadata(written) == absmeta.build_metadata(item)


def test_an_old_full_audible_json_is_rewritten_and_metadata_json_still_ours(tmp_path: Path):
    """A folder from before the allow-list: audible.json holds the whole item.
    The next run replaces it, and still recognises metadata.json as stacks'
    own (built from the old audible.json), so it is refreshed, not KEPT."""
    item = {**MOSSFLOWER, **ACCOUNT_FIELDS}
    (tmp_path / "audible.json").write_text(json.dumps(item))
    (tmp_path / "metadata.json").write_text(json.dumps(absmeta.build_metadata(item), indent=1))
    result = absmeta.write_sidecars(tmp_path, item)
    assert result.metadata is not None and not result.kept
    assert not set(ACCOUNT_FIELDS) & set(json.loads((tmp_path / "audible.json").read_text()))


def test_write_sidecars_overwrites_a_poisoned_legacy_metadata_json(tmp_path: Path):
    (tmp_path / "metadata.json").write_text(json.dumps(MOSSFLOWER))
    absmeta.write_sidecars(tmp_path, MOSSFLOWER)
    written = json.loads((tmp_path / "metadata.json").read_text())
    assert written["series"] == ["Redwall #2"]
    assert "customer_reviews" not in written


def test_absmeta_description_keeps_comparisons():
    meta = absmeta.build_metadata({"asin": "B000000001", "title": "T", "publisher_summary": "a &lt; b and c &gt; d"})
    assert meta["description"] == "a < b and c > d"


MOSS = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "release_date": "2004-10-29",
    "product_images": {"500": "https://example.invalid/c.jpg"},
}


def test_sidecar_write_replaces_a_planted_symlink_not_its_target(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    book = tmp_path / "book"
    book.mkdir()
    (book / "metadata.json").symlink_to(victim)
    (book / "audible.json").symlink_to(victim)

    # audible.json is stacks' own: always rewritten, through a rename
    r = absmeta.write_sidecars(book, MOSS)
    assert victim.read_text() == "precious"
    assert not (book / "audible.json").is_symlink()
    assert json.loads((book / "audible.json").read_text())["asin"] == MOSS["asin"]
    # a symlinked metadata.json is not provably stacks' own: kept by default
    assert r.metadata is None and (book / "metadata.json").is_symlink()

    absmeta.write_sidecars(book, MOSS, force=True)
    assert victim.read_text() == "precious"
    assert not (book / "metadata.json").is_symlink()
    assert json.loads((book / "metadata.json").read_text())["authors"] == ["Brian Jacques"]


def _meta(book):
    return json.loads((book / "metadata.json").read_text())


def test_absent_metadata_json_is_written(tmp_path):
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is not None
    assert _meta(tmp_path)["title"] == "Mossflower"


def test_legacy_raw_dump_is_replaced(tmp_path):
    (tmp_path / "metadata.json").write_text(json.dumps(MOSS))  # has product_images
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is not None
    assert _meta(tmp_path)["authors"] == ["Brian Jacques"]

    (tmp_path / "metadata.json").write_text(json.dumps({"authors": [{"name": "X"}]}))
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is not None


def test_unedited_stacks_output_is_refreshed(tmp_path):
    absmeta.write_sidecars(tmp_path, MOSS)
    newer = dict(MOSS, title="Mossflower (Redwall, Book 2)")
    assert absmeta.write_sidecars(tmp_path, newer).metadata is not None
    assert _meta(tmp_path)["title"] == "Mossflower (Redwall, Book 2)"


def test_pre_pruning_stacks_output_is_refreshed(tmp_path):
    # what stacks wrote before empty keys were dropped: nulls and []
    (tmp_path / "audible.json").write_text(json.dumps(MOSS))
    (tmp_path / "metadata.json").write_text(json.dumps(absmeta._full_metadata(MOSS)))
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is not None
    assert "series" not in _meta(tmp_path)


def test_edited_or_foreign_metadata_json_is_kept(tmp_path):
    absmeta.write_sidecars(tmp_path, MOSS)
    edited = dict(_meta(tmp_path), title="My Own Title")
    (tmp_path / "metadata.json").write_text(json.dumps(edited))
    r = absmeta.write_sidecars(tmp_path, MOSS)
    assert r.metadata is None and r.kept
    assert _meta(tmp_path)["title"] == "My Own Title"
    assert r.raw.name == "audible.json"

    assert absmeta.write_sidecars(tmp_path, MOSS, force=True).metadata is not None
    assert _meta(tmp_path)["title"] == "Mossflower"


def test_unparseable_metadata_json_is_kept(tmp_path):
    (tmp_path / "metadata.json").write_text("{not json")
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is None
    assert (tmp_path / "metadata.json").read_text() == "{not json"


def test_abs_written_metadata_json_without_audible_json_is_kept(tmp_path):
    (tmp_path / "metadata.json").write_text(json.dumps({"title": "Mossflower", "authors": ["Brian Jacques"]}))
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is None


def test_double_encoded_entities_decode_as_before():
    meta = absmeta.build_metadata({"title": "Tom &amp;amp; Jerry", "publisher_summary": "<p>a &amp;lt; b</p>"})
    assert meta["title"] == "Tom & Jerry"
    assert meta["description"] == "a < b"


def test_no_null_or_empty_array_is_written(tmp_path):
    absmeta.write_sidecars(tmp_path, {"asin": "B000000001", "title": "Solo", "narrators": [], "series": []})
    meta = _meta(tmp_path)
    assert meta == {"title": "Solo", "asin": "B000000001"}


MOSS_WITH_SUMMARY = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "release_date": "2004-10-29",
    "publisher_summary": "<p>Martin &amp; friends</p>",
    "product_images": {"500": "https://example.invalid/c.jpg"},
}


def test_digest_is_recorded_in_sha256sum_format(tmp_path):
    absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY)
    digest, name = (tmp_path / absmeta.DIGEST_FILENAME).read_text().split()
    assert name == "metadata.json"
    assert digest == hashlib.sha256((tmp_path / "metadata.json").read_bytes()).hexdigest()


def test_own_file_is_refreshed_after_build_metadata_changes(tmp_path, monkeypatch):
    absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY)
    real = absmeta.build_metadata
    monkeypatch.setattr(absmeta, "build_metadata", lambda item, chapters=None: dict(real(item), subtitle="new shape"))
    monkeypatch.setattr(absmeta, "_full_metadata", lambda item, chapters=None: {})
    assert absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY).metadata is not None
    assert _meta(tmp_path)["subtitle"] == "new shape"


def test_edit_after_digest_is_kept_with_an_uncertain_reason(tmp_path):
    absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY)
    (tmp_path / "metadata.json").write_text(json.dumps(dict(_meta(tmp_path), title="Mine")))
    r = absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY)
    assert r.metadata is None
    assert r.kept == "differs from what stacks last wrote (edited in Audiobookshelf?) — kept; use --force to replace"
    assert _meta(tmp_path)["title"] == "Mine"


def test_older_stacks_output_without_digest_is_refreshed(tmp_path):
    # the Aug-27 stacks stripped the description differently, so today's
    # build doesn't reproduce it, and it wrote no digest
    old = dict(absmeta._full_metadata(MOSS_WITH_SUMMARY), description="<p>Martin & friends</p>")
    (tmp_path / "audible.json").write_text(json.dumps(MOSS_WITH_SUMMARY))
    (tmp_path / "metadata.json").write_text(json.dumps(old))
    assert absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY).metadata is not None
    assert _meta(tmp_path)["description"] == "Martin & friends"
    assert (tmp_path / absmeta.DIGEST_FILENAME).exists()


def _abs_saved(item):
    """What Audiobookshelf's "store metadata with item" writes for a book."""
    m = absmeta._full_metadata(item)
    return {
        "tags": [],
        "chapters": [{"id": 0, "start": 0, "end": 10, "title": "One"}],
        **{k: v for k, v in m.items() if k != "tags"},
        "explicit": False,
        "abridged": False,
    }


def test_files_not_shaped_like_stacks_output_are_kept_without_a_digest(tmp_path):
    shaped = dict(absmeta.build_metadata(MOSS_WITH_SUMMARY), title="Hand-edited")
    cases = {
        "abs-saved": _abs_saved(MOSS_WITH_SUMMARY),
        "other book": dict(shaped, asin="B000000009"),
        "no asin": {k: v for k, v in shaped.items() if k != "asin"},
        "extra key": dict(shaped, rating=5),
        "wrong type": dict(shaped, explicit="yes"),
    }
    for why, meta in cases.items():
        (tmp_path / "metadata.json").write_text(json.dumps(meta))
        assert absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY).metadata is None, why
        assert _meta(tmp_path) == meta, why

    # the same stacks-shaped file is ours only while no digest was recorded
    (tmp_path / "metadata.json").write_text(json.dumps(shaped))
    assert absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY).metadata is not None
    (tmp_path / "metadata.json").write_text(json.dumps(shaped))
    assert absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY).metadata is None


def test_malformed_digest_counts_as_none(tmp_path):
    (tmp_path / absmeta.DIGEST_FILENAME).write_text("not a digest\n")
    (tmp_path / "metadata.json").write_text(json.dumps(absmeta.build_metadata(MOSS_WITH_SUMMARY)))
    assert absmeta.write_sidecars(tmp_path, MOSS_WITH_SUMMARY).metadata is not None


@pytest.mark.parametrize("seq", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_float_sequence_is_dropped_not_written_as_text(seq):
    # an item that wasn't cleaned can carry a float; "Redwall #nan" is wrong
    item = {"series": [{"title": "Redwall", "sequence": seq}]}
    assert absmeta.series_labels(item) == ["Redwall"]
    assert absmeta._text(seq) is None and absmeta._text(2.5) == "2.5"
