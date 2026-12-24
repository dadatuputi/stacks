"""Review batch B: safe writes, sidecar ownership, untrusted names/ASINs,
audit/doctor robustness, one release-date helper."""

import json
import os
import stat

import pytest

from stacks import absmeta, audit, doctor, organizer, utils

MOSS = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "release_date": "2004-10-29",
    "product_images": {"500": "https://example.invalid/c.jpg"},
}


def _book(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# --- 1. atomic, symlink-safe writes -------------------------------------------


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


def test_atomic_write_keeps_old_file_on_failure_and_leaves_no_temp(tmp_path):
    target = tmp_path / "f.json"
    target.write_text("old")
    with pytest.raises(RuntimeError):
        with utils.atomic_open(target) as f:
            f.write(b"half")
            raise RuntimeError
    assert target.read_text() == "old"
    assert os.listdir(tmp_path) == ["f.json"]


def test_atomic_write_mode_matches_a_plain_open(tmp_path):
    utils.atomic_write(tmp_path / "new", "x")
    plain = tmp_path / "plain"
    plain.write_text("x")
    assert stat.S_IMODE((tmp_path / "new").stat().st_mode) == stat.S_IMODE(plain.stat().st_mode)
    os.chmod(plain, 0o640)
    utils.atomic_write(plain, "y")
    assert stat.S_IMODE(plain.stat().st_mode) == 0o640  # an existing file keeps its mode


def test_place_part_never_writes_through_a_planted_symlink(tmp_path, monkeypatch):
    victim = tmp_path / "victim"
    victim.write_text("precious")
    src = _book(tmp_path / "src.m4b", b"book")
    dest = tmp_path / "out" / "Book.m4b"
    dest.parent.mkdir()
    dest.with_name("Book.m4b.part").symlink_to(victim)
    monkeypatch.setattr(organizer.os, "rename", lambda a, b: (_ for _ in ()).throw(OSError(18, "EXDEV")))
    organizer._place(src, dest, copy=True)
    assert victim.read_text() == "precious"
    assert dest.read_bytes() == b"book" and not dest.with_name("Book.m4b.part").exists()


def test_cover_pdf_and_aliases_are_written_atomically(tmp_path, monkeypatch):
    calls = []
    real = utils.atomic_open

    def spy(path, **k):
        calls.append(os.path.basename(path))
        return real(path, **k)

    monkeypatch.setattr(utils, "atomic_open", spy)
    organizer.write_suggested_aliases(tmp_path / "author_aliases.suggested.json", {"a": "b"})

    class Art(bytes):
        imageformat = 13

    monkeypatch.setattr(organizer, "MP4", lambda p: type("M", (), {"tags": {"covr": [Art(b"jpg")]}})())
    assert organizer.extract_cover(tmp_path / "x.m4b", tmp_path / "cover").read_bytes() == b"jpg"

    pdfs = tmp_path / "pdfs"
    _book(pdfs / f"{MOSS['asin']}.pdf", b"%PDF")
    src = _book(tmp_path / "in" / "m.m4b")
    monkeypatch.setattr(organizer, "file_asin", lambda p: None)
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    organizer.apply_plan(entries, tmp_path / "lib", pdfs, write_cover=False, copy=True)
    assert (tmp_path / "lib" / entries[0].dir / entries[0].pdf_name).read_bytes() == b"%PDF"
    assert {"author_aliases.suggested.json", "cover.jpg", entries[0].pdf_name, "audible.json", "metadata.json"} <= set(
        calls
    )


# --- 2. an unidentifiable file at the destination ------------------------------


def test_untagged_file_at_destination_is_not_treated_as_this_book(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    src = _book(tmp_path / "in.m4b", b"new")
    monkeypatch.setattr(organizer, "file_asin", lambda p: None)
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    stranger = _book(lib / entries[0].dir / entries[0].m4b_name, b"someone else's")

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)

    assert stranger.read_bytes() == b"someone else's"
    assert not (stranger.parent / "audible.json").exists()
    assert not (stranger.parent / "metadata.json").exists()
    assert entries[0].why == "asin (folder taken)"
    placed = lib / entries[0].dir / entries[0].m4b_name
    assert placed.read_bytes() == b"new" and placed.name.endswith(f"[{MOSS['asin']}].m4b")
    assert "SKIP" not in log[-1]


def test_same_book_by_sidecar_is_still_skipped(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    src = _book(tmp_path / "in.m4b", b"new")
    monkeypatch.setattr(organizer, "file_asin", lambda p: None)
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    have = _book(lib / entries[0].dir / entries[0].m4b_name, b"have")
    (have.parent / "audible.json").write_text(json.dumps({"asin": MOSS["asin"]}))
    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)
    assert "SKIP (exists" in log[-1] and src.exists() and have.read_bytes() == b"have"


# --- 3. metadata.json ownership -------------------------------------------------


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
    raw, meta = r  # still unpacks like the old tuple
    assert raw.name == "audible.json" and meta is None

    assert absmeta.write_sidecars(tmp_path, MOSS, force=True).metadata is not None
    assert _meta(tmp_path)["title"] == "Mossflower"


def test_unparseable_metadata_json_is_kept(tmp_path):
    (tmp_path / "metadata.json").write_text("{not json")
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is None
    assert (tmp_path / "metadata.json").read_text() == "{not json"


def test_abs_written_metadata_json_without_audible_json_is_kept(tmp_path):
    (tmp_path / "metadata.json").write_text(json.dumps({"title": "Mossflower", "authors": ["Brian Jacques"]}))
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is None


def test_apply_plan_and_write_metadata_report_kept_files(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    src = _book(tmp_path / "in.m4b")
    monkeypatch.setattr(organizer, "file_asin", lambda p: MOSS["asin"])
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    folder = lib / entries[0].dir
    _book(folder / entries[0].m4b_name)
    (folder / "metadata.json").write_text('{"title": "hand-edited"}')

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)
    assert any(line.startswith("KEPT ") and "metadata.json" in line for line in log)
    assert _meta(folder) == {"title": "hand-edited"}

    written, kept, failed = organizer.write_metadata([(folder, MOSS)])
    assert written == 1 and kept == [folder / "metadata.json"] and failed == []
    written, kept, failed = organizer.write_metadata([(folder, MOSS)], force=True)
    assert kept == [] and _meta(folder)["title"] == "Mossflower"


# --- 4/10. year and the release-date helper ------------------------------------


def test_release_date_precedence_and_year_shape():
    assert utils.release_date({"release_date": "2004-10-29", "publication_datetime": "1999-01-01T00:00:00Z"}) == (
        "2004",
        "2004-10-29",
    )
    assert utils.release_date({"issue_date": "", "publication_datetime": "2003-05-01T08:00:00Z"}) == (
        "2003",
        "2003-05-01",
    )
    assert utils.release_date({"release_date": "2003"}) == ("2003", "2003")
    assert utils.release_date({"release_date": "../.."}) == (None, "../..")
    assert utils.release_date({"release_date": "20031"}) == (None, "20031")
    assert utils.release_date({"release_date": 2003}) == ("2003", "2003")
    assert utils.release_date({}) == (None, None)


def test_folder_year_rung_ignores_a_malformed_year(tmp_path):
    a = {"asin": "B000000001", "title": "Dune", "authors": [{"name": "F"}], "release_date": "/../x"}
    b = {"asin": "B000000002", "title": "Dune", "authors": [{"name": "F"}], "release_date": "1999-01-01"}
    entries = organizer.plan({x["asin"]: x for x in (a, b)}, {tmp_path / "a": a["asin"], tmp_path / "b": b["asin"]}, {})
    assert entries[0].year == "" and entries[1].year == "1999"
    assert all(".." not in e.book for e in entries)
    assert all(e.why == "asin" for e in entries)  # year rung can't separate them


def test_absmeta_and_organizer_share_the_date():
    item = {
        "release_date": "2004-10-29",
        "publication_datetime": "1990-01-01T00:00:00Z",
        "asin": "B000000001",
        "title": "T",
        "authors": [{"name": "A"}],
    }
    entry = organizer.plan({item["asin"]: item}, {"p": item["asin"]}, {})[0]
    assert entry.year == absmeta.build_metadata(item)["publishedYear"] == "2004"


# --- 5/6. ASIN validation and precedence ----------------------------------------


def test_plan_skips_invalid_asins(tmp_path):
    bad = {"asin": "../../etc", "title": "X", "authors": [{"name": "A"}]}
    good = {"asin": "B000000001", "title": "Y", "authors": [{"name": "A"}]}
    entries = organizer.plan(
        {bad["asin"]: bad, good["asin"]: good}, {tmp_path / "a": bad["asin"], tmp_path / "b": good["asin"]}, {}
    )
    assert [e.asin for e in entries] == ["B000000001"]


def test_invalid_sidecar_asin_is_ignored(tmp_path):
    book = _book(tmp_path / "Book" / "Book_B000000003.m4b")
    (book.parent / "audible.json").write_text(json.dumps({"asin": "../evil"}))
    assert organizer.asins_on_disk([tmp_path]) == {"B000000003": book}
    (book.parent / "audible.json").write_text(json.dumps({"asin": "B000000004\n"}))
    assert organizer._sidecar_asin(book.parent / "audible.json") == "B000000004"
    assert utils.valid_asin("B000000004\nX") is None


def test_file_tag_beats_folder_sidecar(tmp_path, monkeypatch):
    book = _book(tmp_path / "Book" / "Book.m4b")
    (book.parent / "audible.json").write_text(json.dumps({"asin": "B00000000S"}))
    monkeypatch.setattr(organizer, "tag_asin", lambda p: "B00000000T")
    assert organizer.asins_on_disk([tmp_path]) == {"B00000000T": book}
    monkeypatch.setattr(organizer, "tag_asin", lambda p: None)
    assert organizer.asins_on_disk([tmp_path]) == {"B00000000S": book}


def test_sidecar_read_refuses_symlinks_and_fifos(tmp_path):
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"asin": "B000000001"}))
    (tmp_path / "link.json").symlink_to(real)
    assert organizer._sidecar_asin(tmp_path / "link.json") is None
    os.mkfifo(tmp_path / "fifo.json")
    assert organizer._sidecar_asin(tmp_path / "fifo.json") is None  # and doesn't block


# --- 7. sanitize ----------------------------------------------------------------


def test_sanitize_drops_control_and_format_characters():
    assert utils.sanitize("Evil\u202eKOOB") == "EvilKOOB"
    assert utils.sanitize("Zero\u200bWidth\ufeff") == "ZeroWidth"
    assert utils.sanitize("Del\x7fete\x85") == "Delete"
    assert utils.sanitize("Tab\there") == "Tab here"  # whitespace still collapses, as before


def _old_sanitize(s, maxlen=90):
    """utils.sanitize as it was before Cc/Cf stripping, verbatim."""
    import html
    import re
    import unicodedata

    s = unicodedata.normalize("NFC", html.unescape(s or ""))
    s = utils.strip_audible(s) or s
    s = s.replace("/", " & ").replace("\\", " & ")
    s = re.sub(r'[?"\x00-\x1f]', "", s)
    s = re.sub(r"\s*:\s*", " - ", s)
    s = re.sub(r"[*<>|]", "-", s)
    s = re.sub(r"\s*-\s*-\s*", " - ", s)
    s = re.sub(r"(?<=\w)-\s+", " - ", s)
    s = re.sub(r"\s+", " ", s).strip(" .-")
    if len(s) > maxlen:
        s = s[:maxlen].rstrip(" ,;:-")
    return s or "Unknown"


def test_sanitize_leaves_ordinary_names_alone():
    names = (
        "Brian Jacques - Mossflower",
        "Gabor Maté",
        "三体",
        "Author: Subtitle / Weird*Chars",
        "Twain's Feast: An Audible Original",
        "Émile Zola - L'Assommoir (1877)",
        'a\\b?c"d<e>|f',
        "Tom &amp; Jerry",
        "  .-Trim me-. ",
        "x" * 120,
        "Line\nbreak\ttab",
        "",
        None,
        "😀 emoji 👍🏽",
    )
    for name in names:
        assert utils.sanitize(name) == _old_sanitize(name), name
        assert utils.sanitize(name, 20) == _old_sanitize(name, 20), name


# --- 8. audit -----------------------------------------------------------------


def test_audit_reports_a_broken_symlink_and_carries_on(tmp_path, monkeypatch):
    (tmp_path / "gone.m4b").symlink_to(tmp_path / "nowhere.m4b")
    _book(tmp_path / "ok.m4b")
    monkeypatch.setattr(audit, "_ffprobe", lambda p: {"streams": [{"codec_type": "audio"}], "format": {}})
    rows = audit.audit_dir(tmp_path)
    by = {r["file"]: r for r in rows}
    assert "error" in by["gone.m4b"]
    assert by["ok.m4b"]["audio"] == ["?"] and by["ok.m4b"]["duration_h"] == 0.0
    s = audit.summarize(rows)
    assert [f for f, _ in s["errors"]] == ["gone.m4b"] and s["total_files"] == 1


def test_audit_survives_odd_ffprobe_output(tmp_path, monkeypatch):
    f = _book(tmp_path / "x.m4b")
    for weird in (
        {"streams": "nope", "format": None, "chapters": [None]},
        {"format": {"duration": "N/A"}},
        {"streams": [{"codec_name": "aac"}]},
    ):
        monkeypatch.setattr(audit, "_ffprobe", lambda p, w=weird: w)
        assert "error" not in audit.inspect(f)
    monkeypatch.setattr(audit, "_ffprobe", lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
    assert "boom" in audit.inspect(f)["error"]


# --- 9. doctor ----------------------------------------------------------------


def _fail_loader(_):
    raise ValueError("can't load")


def test_doctor_tells_encrypted_from_damaged_auth(tmp_path):
    from audible.aescipher import detect_file_encryption  # the real probe exists

    path = tmp_path / "auth.json"
    path.write_text(json.dumps({"ciphertext": "x", "salt": "y", "iv": "z"}))
    assert detect_file_encryption(path) == "json"
    assert doctor.check_auth("p", _fail_loader, path).status == "warn"

    # any non-JSON file reads as "bytes" (possibly encrypted): the probe
    # can't tell ciphertext from garbage, so both are a warn, not a fail
    path.write_bytes(b"\x93\x00\xffnot-json")
    assert detect_file_encryption(path) == "bytes"
    assert doctor.check_auth("p", _fail_loader, path).status == "warn"

    for damaged in ("{}", "[1, 2]", "5", json.dumps({"adp_token": "x"})):
        path.write_text(damaged)
        c = doctor.check_auth("p", _fail_loader, path)
        assert c.status == "fail" and "damaged" in c.detail, damaged


def test_doctor_write_probe_leaves_nothing_behind(tmp_path):
    c = doctor.check_download_dir(str(tmp_path), disk_usage=lambda _: type("U", (), {"free": 50 * 1024**3})())
    assert c.status == "ok" and os.listdir(tmp_path) == []


# --- 11. absmeta entity decoding --------------------------------------------------


def test_double_encoded_entities_decode_as_before():
    meta = absmeta.build_metadata({"title": "Tom &amp;amp; Jerry", "publisher_summary": "<p>a &amp;lt; b</p>"})
    assert meta["title"] == "Tom & Jerry"
    assert meta["description"] == "a < b"


# --- 12. empty values never reach metadata.json --------------------------------


def test_no_null_or_empty_array_is_written(tmp_path):
    absmeta.write_sidecars(tmp_path, {"asin": "B000000001", "title": "Solo", "narrators": [], "series": []})
    meta = _meta(tmp_path)
    assert meta == {"title": "Solo", "asin": "B000000001"}
