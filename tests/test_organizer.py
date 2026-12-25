import json
import os
from pathlib import Path

import pytest
from mutagen.mp4 import MP4Cover

from stacks import absmeta, organizer, utils
from stacks.organizer import plan, suggest_aliases


def _item(asin, title, author="Bram Stoker", narrators=None, year=None):
    return {
        "asin": asin,
        "title": title,
        "authors": [{"name": author}],
        "narrators": [{"name": n} for n in (narrators or [])],
        "publication_datetime": f"{year}-01-01" if year else None,
    }


def test_plan_no_collision_uses_base_name():
    by_asin = {"B000000001": _item("B000000001", "Dracula")}
    files = {Path("dracula.m4b"): "B000000001"}
    entries = plan(by_asin, files, {})
    assert entries[0].book == "Bram Stoker - Dracula"
    assert entries[0].why == ""


def test_plan_collision_disambiguates_by_narrator():
    by_asin = {
        "B000000001": _item("B000000001", "Dracula", narrators=["Alan Cumming"]),
        "B000000002": _item("B000000002", "Dracula", narrators=["Tim Curry"]),
    }
    files = {Path("d1.m4b"): "B000000001", Path("d2.m4b"): "B000000002"}
    entries = plan(by_asin, files, {})
    books = {e.book for e in entries}
    assert len(books) == 2
    assert all("(" in b for b in books)
    assert all(e.why == "narrator" for e in entries)


def test_plan_collision_falls_back_to_asin_when_narrators_tie():
    by_asin = {
        "B000000001": _item("B000000001", "Same Book", narrators=["Same Narrator"], year="2015"),
        "B000000002": _item("B000000002", "Same Book", narrators=["Same Narrator"], year="2015"),
    }
    files = {Path("a.m4b"): "B000000001", Path("b.m4b"): "B000000002"}
    entries = plan(by_asin, files, {})
    books = {e.book for e in entries}
    assert len(books) == 2
    assert all("[" in b for b in books)  # ASIN-qualified


def test_plan_applies_author_aliases():
    by_asin = {"B000000001": _item("B000000001", "Book", author="J.R.R. Tolkien")}
    files = {Path("f.m4b"): "B000000001"}
    entries = plan(by_asin, files, {"J.R.R. Tolkien": "J. R. R. Tolkien"})
    assert entries[0].author == "J. R. R. Tolkien"


def test_suggest_aliases_merges_initials_and_full_names():
    items = [
        _item("B000000001", "T1", author="L.M. Montgomery"),
        _item("B000000002", "T2", author="Lucy Maud Montgomery"),
    ]
    out = suggest_aliases(items)
    assert out.get("L.M. Montgomery") == "Lucy Maud Montgomery"


def test_suggest_aliases_never_merges_different_people():
    items = [_item("B000000001", "T1", author="Robert Bly"), _item("B000000002", "T2", author="Robert Moore")]
    out = suggest_aliases(items)
    assert out == {}


def test_apply_plan_writes_abs_metadata_and_raw_dump(tmp_path):
    from stacks.organizer import apply_plan

    src = tmp_path / "in" / "dracula.m4b"
    src.parent.mkdir()
    src.write_bytes(b"not really an m4b")
    item = _item("B000000001", "Dracula", narrators=["Alan Cumming"], year=1897)
    item["series"] = [{"title": "Classics", "sequence": "3"}]
    entries = plan({"B000000001": item}, {src: "B000000001"}, {})

    out = tmp_path / "out"
    apply_plan(entries, out, pdf_dir=None, write_cover=False, copy=False)
    book_dir = out / entries[0].dir

    assert json.loads((book_dir / "audible.json").read_text()) == item  # every key is a product field
    meta = json.loads((book_dir / "metadata.json").read_text())
    assert meta["authors"] == ["Bram Stoker"]
    assert meta["series"] == ["Classics #3"]
    assert "publication_datetime" not in meta


def test_apply_plan_refreshes_metadata_for_an_already_organized_book(tmp_path, monkeypatch):
    from stacks.organizer import apply_plan

    src = tmp_path / "in" / "dracula.m4b"
    src.parent.mkdir()
    src.write_bytes(b"not really an m4b")
    item = _item("B000000001", "Dracula")
    entries = plan({"B000000001": item}, {src: "B000000001"}, {})

    out = tmp_path / "out"
    book_dir = out / entries[0].dir
    book_dir.mkdir(parents=True)
    placed = book_dir / entries[0].m4b_name
    placed.write_bytes(b"already here")
    # stacks tags every book it downloads; this stands in for that tag
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B000000001" if p == placed else None)
    # a legacy raw dump under the name Audiobookshelf reads as authoritative
    (book_dir / "metadata.json").write_text(json.dumps(item))

    log = apply_plan(entries, out, pdf_dir=None, write_cover=False, copy=False)

    assert "SKIP" in log[0]
    assert json.loads((book_dir / "metadata.json").read_text())["authors"] == ["Bram Stoker"]
    assert (book_dir / "audible.json").exists()
    assert src.exists()  # the skip must not consume the source file


def test_place_is_atomic_and_leaves_no_part(tmp_path, monkeypatch):
    src = tmp_path / "src.m4b"
    src.write_bytes(b"book")
    dest = tmp_path / "out" / "Book.m4b"
    dest.parent.mkdir()

    def broken_copy(a, b, *args):
        b.write(b"bo")
        raise KeyboardInterrupt

    # a context, not monkeypatch.undo(): that would also undo conftest's isolation
    with monkeypatch.context() as m:
        # cross-drive: rename fails, the copy is interrupted part way
        m.setattr(organizer.os, "rename", lambda a, b: (_ for _ in ()).throw(OSError(18, "EXDEV")))
        with monkeypatch.context() as copy:
            copy.setattr(utils.shutil, "copyfileobj", broken_copy)
            with pytest.raises(KeyboardInterrupt):
                organizer._place(src, dest, copy=False)
        assert not dest.exists() and src.exists()  # a rerun will place it properly
        assert not dest.with_name("Book.m4b.part").exists()  # the partial copy is cleaned up

        organizer._place(src, dest, copy=False)  # cross-drive path completes
        assert dest.read_bytes() == b"book" and not src.exists()
        assert not dest.with_name("Book.m4b.part").exists()

    src.write_bytes(b"two")
    dest2 = dest.with_name("Two.m4b")
    organizer._place(src, dest2, copy=False)  # same drive: plain rename
    assert dest2.read_bytes() == b"two" and not src.exists()
    organizer._place(dest2, dest2.with_name("Copy.m4b"), copy=True)
    assert dest2.exists() and dest2.with_name("Copy.m4b").read_bytes() == b"two"


def test_long_cjk_editions_keep_their_disambiguating_suffix():
    a = {"asin": "B00000000A", "title": "長" * 90, "authors": [{"name": "著者"}], "narrators": [{"name": "語一"}]}
    b = dict(a, asin="B00000000B", narrators=[{"name": "語二"}])
    entries = organizer.plan({a["asin"]: a, b["asin"]: b}, {Path("a.m4b"): a["asin"], Path("b.m4b"): b["asin"]}, {})
    names = {e.book for e in entries}
    assert len(names) == 2
    assert all(n.endswith(("(語一)", "(語二)")) for n in names)
    assert all(len((n + ".m4b.part").encode("utf-8")) <= 255 for n in names)
    taken = organizer.book_name(entries[0].base, " [B00000000B]")
    assert taken.endswith("[B00000000B]") and len(taken.encode("utf-8")) <= organizer._BOOK_BYTES


def _book_file(path, asin):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return path


ITEM_A = {
    "asin": "B00000000A",
    "title": "Dune",
    "authors": [{"name": "Frank Herbert"}],
    "narrators": [{"name": "Scott Brick"}],
}


ITEM_B = {
    "asin": "B00000000B",
    "title": "Dune",
    "authors": [{"name": "Frank Herbert"}],
    "narrators": [{"name": "Full Cast"}],
}


def test_apply_plan_does_not_overwrite_another_editions_folder(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    existing = _book_file(lib / "Frank Herbert" / "Frank Herbert - Dune" / "Frank Herbert - Dune.m4b", "A")
    absmeta.write_sidecars(existing.parent, ITEM_A)
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B00000000A" if p == existing else "B00000000B")

    incoming = _book_file(tmp_path / "in" / "new.m4b", "B")
    entries = organizer.plan({ITEM_B["asin"]: ITEM_B}, {incoming: ITEM_B["asin"]}, {})
    organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)

    assert json.loads((existing.parent / "audible.json").read_text())["asin"] == "B00000000A"
    moved = lib / "Frank Herbert" / "Frank Herbert - Dune [B00000000B]" / "Frank Herbert - Dune [B00000000B].m4b"
    assert moved.exists() and not incoming.exists()


def test_sidecar_targets_skip_folders_with_several_books(tmp_path, monkeypatch):
    asins = {}
    flat = tmp_path / "Audiobooks"
    for name, asin in [("a.m4b", "B00000000A"), ("b.m4b", "B00000000B")]:
        asins[_book_file(flat / name, asin)] = asin
    one = _book_file(flat / "Author" / "Book" / "Book.m4b", "B00000000A")
    asins[one] = "B00000000A"
    stray = _book_file(flat / "stray.m4b", None)
    asins[stray] = None
    monkeypatch.setattr(organizer, "file_asin", asins.get)

    targets, unmatched, mixed = organizer.sidecar_targets(flat, {"B00000000A": ITEM_A, "B00000000B": ITEM_B})
    assert targets == [(one.parent, ITEM_A)]
    assert unmatched == [stray]
    assert mixed == [flat]


def test_apply_plan_reads_folder_sidecar_when_file_differs(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    folder = lib / "Frank Herbert" / "Frank Herbert - Dune"
    folder.mkdir(parents=True)
    (folder / "Dune part 1.m4b").write_bytes(b"x")  # other edition, other filename
    (folder / "audible.json").write_text('{"asin": "B00000000A"}')
    item = {"asin": "B00000000B", "title": "Dune", "authors": [{"name": "Frank Herbert"}]}
    src = tmp_path / "in.m4b"
    src.write_bytes(b"x")
    monkeypatch.setattr(organizer, "file_asin", lambda p: None)
    entries = organizer.plan({item["asin"]: item}, {src: item["asin"]}, {})
    organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)
    assert '"B00000000A"' in (folder / "audible.json").read_text()
    assert (
        lib / "Frank Herbert" / "Frank Herbert - Dune [B00000000B]" / "Frank Herbert - Dune [B00000000B].m4b"
    ).exists()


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
    utils.write_json(tmp_path / "author_aliases.suggested.json", {"a": "b"})

    class Art(bytes):
        imageformat = 13

    monkeypatch.setattr(organizer, "MP4", lambda p: type("M", (), {"tags": {"covr": [Art(b"jpg")]}})())
    assert organizer.extract_cover(tmp_path / "x.m4b", tmp_path / "cover").read_bytes() == b"jpg"
    Art.imageformat = MP4Cover.FORMAT_PNG
    assert organizer.extract_cover(tmp_path / "x.m4b", tmp_path / "cover").name == "cover.png"

    pdfs = tmp_path / "pdfs"
    _book(pdfs / f"{MOSS['asin']}.pdf", b"%PDF")
    src = _book(tmp_path / "in" / "m.m4b")
    monkeypatch.setattr(organizer, "file_asin", lambda p: None)
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    organizer.apply_plan(entries, tmp_path / "lib", pdfs, write_cover=False, copy=True)
    pdf_name = f"{entries[0].book}.pdf"
    assert (tmp_path / "lib" / entries[0].dir / pdf_name).read_bytes() == b"%PDF"
    assert {"author_aliases.suggested.json", "cover.jpg", pdf_name, "audible.json", "metadata.json"} <= set(calls)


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


def _meta(book):
    return json.loads((book / "metadata.json").read_text())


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


MOSS_WITH_SUMMARY = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "release_date": "2004-10-29",
    "publisher_summary": "<p>Martin &amp; friends</p>",
    "product_images": {"500": "https://example.invalid/c.jpg"},
}


def test_legacy_organized_book_is_skipped_and_migrated_not_copied_again(tmp_path):
    lib = tmp_path / "lib"
    src = tmp_path / "downloads" / "Mossflower.m4b"
    src.parent.mkdir()
    src.write_bytes(b"new copy")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    folder = lib / entries[0].dir
    folder.mkdir(parents=True)
    # the old layout: an .m4b with no ASIN tag and no _ASIN name, the raw
    # Audible dump as metadata.json, and no audible.json
    (folder / entries[0].m4b_name).write_bytes(b"old copy")
    (folder / "metadata.json").write_text(json.dumps(MOSS_WITH_SUMMARY))

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=True)

    assert log == [f"SKIP (exists, metadata refreshed): {folder / entries[0].m4b_name}"]
    assert [p.name for p in lib.iterdir()] == [entries[0].author]
    assert [p.name for p in (lib / entries[0].author).iterdir()] == [entries[0].book]
    assert (folder / entries[0].m4b_name).read_bytes() == b"old copy"
    assert _meta(folder)["authors"] == ["Brian Jacques"]  # ABS schema now
    assert json.loads((folder / "audible.json").read_text()) == absmeta.product_record(MOSS_WITH_SUMMARY)


def test_metadata_json_asin_still_sends_another_edition_to_the_asin_rung(tmp_path):
    lib = tmp_path / "lib"
    src = tmp_path / "in.m4b"
    src.write_bytes(b"x")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    folder = lib / entries[0].dir
    folder.mkdir(parents=True)
    (folder / entries[0].m4b_name).write_bytes(b"other")
    (folder / "metadata.json").write_text(json.dumps(dict(MOSS_WITH_SUMMARY, asin="B000000009")))

    organizer.apply_plan(entries, lib, None, write_cover=False, copy=True)
    assert entries[0].why == "asin (folder taken)"
    assert (lib / entries[0].dir / entries[0].m4b_name).read_bytes() == b"x"
    assert json.loads((folder / "metadata.json").read_text())["asin"] == "B000000009"


def _failing_sidecars(monkeypatch, bad_folder_name):
    real = absmeta.write_sidecars

    def write(folder, item, force=False):
        if folder.name == bad_folder_name:
            raise PermissionError(13, "Permission denied")
        return real(folder, item, force=force)

    monkeypatch.setattr(absmeta, "write_sidecars", write)


def test_write_metadata_reports_a_failed_folder_and_goes_on(tmp_path, monkeypatch):
    bad, good = tmp_path / "bad", tmp_path / "good"
    bad.mkdir()
    good.mkdir()
    _failing_sidecars(monkeypatch, "bad")
    written, kept, failed = organizer.write_metadata([(bad, MOSS_WITH_SUMMARY), (good, MOSS_WITH_SUMMARY)])
    assert written == 1 and kept == [] and failed == [(bad, "Permission denied")]
    assert _meta(good)["title"] == "Mossflower"


def test_apply_plan_reports_a_failed_folder_and_goes_on(tmp_path, monkeypatch):
    other = dict(MOSS_WITH_SUMMARY, asin="B000000002", title="Redwall")
    srcs = {}
    for item in (MOSS_WITH_SUMMARY, other):
        p = tmp_path / "in" / f"{item['title']}_{item['asin']}.m4b"
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(b"x")
        srcs[p] = item["asin"]
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY, other["asin"]: other}, srcs, {})
    moss = next(e for e in entries if e.asin == MOSS_WITH_SUMMARY["asin"])
    _failing_sidecars(monkeypatch, moss.dir.name)
    log = organizer.apply_plan(entries, tmp_path / "lib", None, write_cover=False, copy=True)
    errors = [line for line in log if line.startswith(organizer.FAILED)]
    assert len(errors) == 1 and "Permission denied" in errors[0]
    redwall = next(e for e in entries if e.asin == other["asin"])
    assert _meta(tmp_path / "lib" / redwall.dir)["title"] == "Redwall"
    assert errors[0] in organizer.problems(log)


def test_skipped_count_and_problems():
    log = [
        f"{organizer.SKIPPED}/x/a.m4b",
        "KEPT /y/metadata.json: edited",
        "Author/Book/b.m4b",
        f"{organizer.FAILED}/z: couldn't write",
    ]
    assert organizer.skipped_count(log) == 1
    assert organizer.problems(log) == [log[0], log[1], log[3]]


def test_sidecar_targets_never_target_a_library_root_even_for_one_loose_book(tmp_path, monkeypatch):
    root = tmp_path / "Audiobooks"
    loose = _book_file(root / "a.m4b", "B00000000A")
    filed = _book_file(root / "Frank Herbert" / "Dune (Full Cast)" / "Dune.m4b", "B00000000B")
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B00000000A" if p == loose else "B00000000B")
    targets, unmatched, mixed = organizer.sidecar_targets(root, {"B00000000A": ITEM_A, "B00000000B": ITEM_B})
    assert targets == [(filed.parent, ITEM_B)] and unmatched == [] and mixed == [root]
    assert loose.exists() and not (root / "metadata.json").exists()


def test_sidecar_targets_never_target_a_library_root_whose_other_books_arent_m4b(tmp_path, monkeypatch):
    """One loose .m4b and an mp3 book in a subfolder: the root is still a
    library root, not that one book's folder."""
    root = tmp_path / "Audiobooks"
    loose = _book_file(root / "a.m4b", "B00000000A")
    _book_file(root / "Other Author" / "MP3 Book" / "01.mp3", "")
    _book_file(root / ".stacks-scratch" / "x", "")  # a dot folder doesn't count
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B00000000A")
    targets, unmatched, mixed = organizer.sidecar_targets(root, {"B00000000A": ITEM_A})
    assert targets == [] and unmatched == [] and mixed == [root]
    assert loose.exists() and not (root / "metadata.json").exists()


def test_sidecar_targets_take_a_book_folder_with_only_dot_subfolders(tmp_path, monkeypatch):
    book = tmp_path / "Frank Herbert - Dune"
    _book_file(book / "Frank Herbert - Dune.m4b", "B00000000A")
    (book / ".stacks-tmp").mkdir()
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B00000000A")
    targets, _, mixed = organizer.sidecar_targets(book, {"B00000000A": ITEM_A})
    assert targets == [(book, ITEM_A)] and mixed == []


def test_sidecar_targets_skip_a_root_with_an_unmatched_loose_book(tmp_path, monkeypatch):
    """A matched and an unmatched .m4b side by side: the folder's sidecars
    would describe one book for both."""
    book = tmp_path / "Frank Herbert - Dune"
    _book_file(book / "Frank Herbert - Dune.m4b", "B00000000A")
    stray = _book_file(book / "Something Else.m4b", "")
    monkeypatch.setattr(organizer, "file_asin", lambda p: None if p == stray else "B00000000A")
    targets, unmatched, mixed = organizer.sidecar_targets(book, {"B00000000A": ITEM_A})
    assert targets == [] and unmatched == [stray] and mixed == [book]


def test_sidecar_targets_skip_a_book_folder_with_an_extras_subfolder(tmp_path, monkeypatch):
    book = tmp_path / "Frank Herbert - Dune"
    _book_file(book / "Frank Herbert - Dune.m4b", "B00000000A")
    _book_file(book / "Extras" / "map.jpg", "")
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B00000000A")
    targets, _, mixed = organizer.sidecar_targets(book, {"B00000000A": ITEM_A})
    assert targets == [] and mixed == [book]


def test_sidecar_targets_take_a_single_book_folder_given_as_the_root(tmp_path, monkeypatch):
    """`stacks metadata "Lib/Author/Author - Title"` wrote nothing and exited
    1 once the root was never a target."""
    from stacks import ops

    book = tmp_path / "Lib" / "Frank Herbert" / "Frank Herbert - Dune"
    _book_file(book / "Frank Herbert - Dune.m4b", "B00000000A")
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B00000000A")
    targets, unmatched, mixed = organizer.sidecar_targets(book, {"B00000000A": ITEM_A})
    assert targets == [(book, ITEM_A)] and unmatched == [] and mixed == []
    result = ops.write_metadata(book, [ITEM_A])
    assert result.written == 1 and _meta(book)["title"] == "Dune"


def _two_books(tmp_path):
    other = dict(MOSS_WITH_SUMMARY, asin="B000000002", title="Redwall")
    srcs = {}
    for item in (MOSS_WITH_SUMMARY, other):
        p = _book(tmp_path / "in" / f"{item['title']}_{item['asin']}.m4b")
        srcs[p] = item["asin"]
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY, other["asin"]: other}, srcs, {})
    moss = next(e for e in entries if e.asin == MOSS_WITH_SUMMARY["asin"])
    redwall = next(e for e in entries if e.asin == other["asin"])
    return entries, moss, redwall


def test_a_book_that_cant_be_placed_fails_and_the_run_goes_on(tmp_path):
    """A plain file where a folder should be: mkdir raises. That used to
    abort the run and lose the log of books already moved."""
    entries, moss, redwall = _two_books(tmp_path)
    lib = tmp_path / "lib"
    _book(lib / moss.dir, b"a file, not a folder")
    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)
    failed = organizer.failures(log)
    assert len(failed) == 1 and failed[0].startswith(organizer.UNPLACED) and moss.src.name in failed[0]
    assert failed[0] in organizer.problems(log)
    assert moss.src.exists()  # left where it was
    assert (lib / redwall.dir / redwall.m4b_name).exists() and f"{redwall.dir}/{redwall.m4b_name}" in log
    assert organizer.skipped_count(log) == 1


def test_a_cover_or_pdf_that_cant_be_written_is_only_a_warning(tmp_path, monkeypatch):
    entries, moss, _redwall = _two_books(tmp_path)
    pdfs = tmp_path / "pdfs"
    _book(pdfs / f"{moss.asin}.pdf", b"%PDF-1")
    lib = tmp_path / "lib"
    _book(lib / moss.dir / f"{moss.book}.pdf" / "in the way")  # a folder where the PDF goes

    def no_cover(m4b, dest):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(organizer, "extract_cover", no_cover)
    log = organizer.apply_plan(entries, lib, pdfs, write_cover=True, copy=False)
    warned = [line for line in log if line.startswith(organizer.WARNED)]
    assert len(warned) == 3  # moss's PDF, and both covers
    assert organizer.failures(log) == [] and organizer.skipped_count(log) == 0
    assert all(line in organizer.problems(log) for line in warned)
    assert (lib / moss.dir / moss.m4b_name).exists() and _meta(lib / moss.dir)["title"] == "Mossflower"


def test_replace_puts_a_fresh_download_over_the_organized_copy(tmp_path, monkeypatch):
    """download --redownload --organize left the fresh file loose at the
    download root, beside the organized copy it was meant to replace."""
    src = _book(tmp_path / "Mossflower.m4b", b"fresh")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    folder = tmp_path / entries[0].dir
    old = _book(folder / entries[0].m4b_name, b"old")
    absmeta.write_sidecars(folder, MOSS_WITH_SUMMARY)
    monkeypatch.setattr(organizer, "tag_asin", lambda p: MOSS_WITH_SUMMARY["asin"] if p == old else None)

    log = organizer.apply_plan(entries, tmp_path, None, write_cover=False, copy=False, replace=True)
    assert (folder / entries[0].m4b_name).read_bytes() == b"fresh" and not src.exists()
    assert log == [f"{entries[0].dir}/{entries[0].m4b_name} (replaced the copy already there)"]
    assert [p.name for p in folder.iterdir() if p.name.endswith(".part")] == []


def test_skip_line_says_what_happened_to_the_sidecars(tmp_path, monkeypatch):
    src = _book(tmp_path / "in" / "Mossflower.m4b")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    folder = tmp_path / "lib" / entries[0].dir
    dest = _book(folder / entries[0].m4b_name)
    (folder / "audible.json").write_text(json.dumps({"asin": MOSS_WITH_SUMMARY["asin"]}))
    (folder / "metadata.json").write_text('{"title": "hand-edited"}')
    log = organizer.apply_plan(entries, tmp_path / "lib", None, write_cover=False, copy=True)
    assert f"SKIP (exists, metadata kept): {dest}" in log
    _failing_sidecars(monkeypatch, folder.name)
    log = organizer.apply_plan(entries, tmp_path / "lib", None, write_cover=False, copy=True)
    assert f"SKIP (exists, metadata failed): {dest}" in log and organizer.failures(log)


def test_replace_never_overwrites_on_a_sidecar_alone(tmp_path, monkeypatch):
    """A sidecar names the folder, not the file: an untagged file there may
    be anything, so --redownload leaves it and says so."""
    src = _book(tmp_path / "Mossflower.m4b", b"fresh")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    folder = tmp_path / entries[0].dir
    there = _book(folder / entries[0].m4b_name, b"untagged")
    (folder / "audible.json").write_text(json.dumps({"asin": MOSS_WITH_SUMMARY["asin"]}))
    monkeypatch.setattr(organizer, "tag_asin", lambda p: None)

    log = organizer.apply_plan(entries, tmp_path, None, write_cover=False, copy=False, replace=True)
    assert there.read_bytes() == b"untagged" and src.read_bytes() == b"fresh"
    warned = [line for line in log if line.startswith(organizer.WARNED)]
    assert len(warned) == 1 and "not replaced: couldn't confirm the file there is this book" in warned[0]
    assert warned[0] in organizer.problems(log)


def test_replace_leaves_a_different_tagged_book_at_the_destination_untouched(tmp_path, monkeypatch):
    src = _book(tmp_path / "Mossflower.m4b", b"fresh")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    folder = tmp_path / entries[0].dir
    other = _book(folder / entries[0].m4b_name, b"another book")
    # even a sidecar naming this book doesn't outweigh the file's own tag
    (folder / "audible.json").write_text(json.dumps({"asin": MOSS_WITH_SUMMARY["asin"]}))
    monkeypatch.setattr(organizer, "tag_asin", lambda p: "B000000002" if p == other else None)

    log = organizer.apply_plan(entries, tmp_path, None, write_cover=False, copy=False, replace=True)
    assert other.read_bytes() == b"another book"
    assert json.loads((folder / "audible.json").read_text()) == {"asin": MOSS_WITH_SUMMARY["asin"]}
    placed = tmp_path / entries[0].dir / entries[0].m4b_name
    assert entries[0].why == "asin (folder taken)" and placed.read_bytes() == b"fresh"
    assert organizer.failures(log) == []


def test_replace_finds_the_old_copy_filed_under_a_narrator_folder(tmp_path, monkeypatch):
    """--redownload --organize wrote a second copy at the planned path when
    the old one had been filed under a narrator (or year) folder."""
    src = _book(tmp_path / "Mossflower.m4b", b"fresh")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    elsewhere = tmp_path / entries[0].author / f"{entries[0].base} (Some Narrator)"
    old = _book(elsewhere / f"{entries[0].base} (Some Narrator).m4b", b"old")
    monkeypatch.setattr(organizer, "tag_asin", lambda p: MOSS_WITH_SUMMARY["asin"] if p in (old, src) else None)

    log = organizer.apply_plan(entries, tmp_path, None, write_cover=False, copy=False, replace=True)
    assert old.read_bytes() == b"fresh" and not src.exists()
    assert not (tmp_path / entries[0].dir).exists()
    assert _meta(elsewhere)["title"] == "Mossflower"
    assert log[-1] == f"{old.relative_to(tmp_path).as_posix()} (replaced the copy already there)"


def test_a_cross_drive_move_whose_original_cant_be_removed_is_placed_with_a_warning(tmp_path, monkeypatch):
    entries, moss, redwall = _two_books(tmp_path)
    monkeypatch.setattr(organizer.os, "rename", lambda a, b: (_ for _ in ()).throw(OSError(18, "EXDEV")))
    real_unlink = Path.unlink

    def stuck(self, *a, **k):
        if self == moss.src:
            raise PermissionError(13, "Permission denied")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", stuck)

    log = organizer.apply_plan(entries, tmp_path / "lib", None, write_cover=False, copy=False)
    assert organizer.failures(log) == [] and organizer.skipped_count(log) == 0
    warned = [line for line in log if line.startswith(organizer.WARNED)]
    assert len(warned) == 1 and "original couldn't be removed" in warned[0]
    assert (tmp_path / "lib" / moss.dir / moss.m4b_name).exists() and moss.src.exists()
    assert _meta(tmp_path / "lib" / moss.dir)["title"] == "Mossflower"
    assert not redwall.src.exists()


def _snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_replace_leaves_an_old_copy_that_shares_a_folder_with_other_books(tmp_path, monkeypatch):
    """A flat Author/ folder with two books and the other book's sidecars:
    replacing in place there would overwrite that book's metadata and cover."""
    src = _book(tmp_path / "in" / "Mossflower.m4b", b"fresh")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    lib = tmp_path / "lib"
    flat = lib / entries[0].author
    old = _book(flat / "Mossflower.m4b", b"old")
    other = _book(flat / "Redwall.m4b", b"another book")
    absmeta.write_sidecars(flat, dict(MOSS_WITH_SUMMARY, asin="B000000002", title="Redwall"))
    _book(flat / "cover.jpg", b"redwall cover")
    tags = {old: MOSS_WITH_SUMMARY["asin"], other: "B000000002"}
    monkeypatch.setattr(organizer, "tag_asin", tags.get)
    before = _snapshot(lib)

    log = organizer.apply_plan(entries, lib, None, write_cover=True, copy=False, replace=True)
    assert _snapshot(lib) == before and src.read_bytes() == b"fresh"
    assert log == [
        f"{organizer.WARNED}old copy at {entries[0].author}/Mossflower.m4b shares a folder with other "
        f"books; not replaced (the new download stays at {src})"
    ]
    assert organizer.failures(log) == [] and log[0] in organizer.problems(log)


def test_replace_leaves_a_book_filed_twice_and_names_both_copies(tmp_path, monkeypatch):
    src = _book(tmp_path / "in" / "Mossflower.m4b", b"fresh")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    lib = tmp_path / "lib"
    a = _book(lib / entries[0].dir / entries[0].m4b_name, b"old a")
    b = _book(lib / entries[0].author / "Mossflower (Narrator)" / "Mossflower.m4b", b"old b")
    monkeypatch.setattr(organizer, "tag_asin", lambda p: MOSS_WITH_SUMMARY["asin"] if p in (a, b) else None)
    before = _snapshot(lib)

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False, replace=True)
    assert _snapshot(lib) == before and src.read_bytes() == b"fresh"
    assert len(log) == 1 and log[0].startswith(organizer.WARNED) and "2 copies" in log[0]
    assert a.relative_to(lib).as_posix() in log[0] and b.relative_to(lib).as_posix() in log[0]


def test_replace_uses_the_one_copy_in_its_own_folder_and_warns_about_the_shared_one(tmp_path, monkeypatch):
    src = _book(tmp_path / "in" / "Mossflower.m4b", b"fresh")
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    lib = tmp_path / "lib"
    own = _book(lib / entries[0].dir / entries[0].m4b_name, b"old")
    shared = _book(lib / "Mixed" / "Mossflower.m4b", b"old shared")
    other = _book(lib / "Mixed" / "Redwall.m4b", b"another book")
    tags = {own: MOSS_WITH_SUMMARY["asin"], shared: MOSS_WITH_SUMMARY["asin"], other: "B000000002"}
    monkeypatch.setattr(organizer, "tag_asin", tags.get)

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False, replace=True)
    assert own.read_bytes() == b"fresh" and not src.exists()
    assert shared.read_bytes() == b"old shared" and other.read_bytes() == b"another book"
    assert log[0].startswith(organizer.WARNED) and "Mixed/Mossflower.m4b shares a folder" in log[0]
    assert log[-1] == f"{entries[0].dir}/{entries[0].m4b_name} (replaced the copy already there)"


def test_organized_copies_skips_the_batchs_own_downloads_inside_the_out_tree(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    old = _book(lib / "Brian Jacques" / "Mossflower" / "Mossflower.m4b", b"old")
    fresh = _book(lib / "downloads" / "Mossflower_B000000001.m4b", b"fresh")
    monkeypatch.setattr(organizer, "tag_asin", lambda p: "B000000001")
    assert organizer.organized_copies(lib, {"B000000001"}) == {"B000000001": [old, fresh]}
    assert organizer.organized_copies(lib, {"B000000001"}, exclude=[fresh]) == {"B000000001": [old]}


def test_replace_ignores_a_download_that_sits_inside_the_out_tree(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    src = _book(lib / "0-downloads" / "Mossflower.m4b", b"fresh")  # listed before the old copy
    entries = organizer.plan({MOSS_WITH_SUMMARY["asin"]: MOSS_WITH_SUMMARY}, {src: MOSS_WITH_SUMMARY["asin"]}, {})
    old = _book(lib / entries[0].dir / entries[0].m4b_name, b"old")
    monkeypatch.setattr(organizer, "tag_asin", lambda p: MOSS_WITH_SUMMARY["asin"] if p in (old, src) else None)

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False, replace=True)
    assert old.read_bytes() == b"fresh" and not src.exists()
    assert log == [f"{entries[0].dir}/{entries[0].m4b_name} (replaced the copy already there)"]


def test_replace_leaves_a_copy_beside_another_books_mp3_and_sidecars(tmp_path, monkeypatch):
    """The folder's only .m4b is this book, but its sidecars are another
    book's (an mp3 one): replacing there overwrote that book's audible.json."""
    src = _book(tmp_path / "in" / "Mossflower.m4b", b"fresh")
    asin = MOSS_WITH_SUMMARY["asin"]
    entries = organizer.plan({asin: MOSS_WITH_SUMMARY}, {src: asin}, {})
    lib = tmp_path / "lib"
    folder = lib / entries[0].author / "Shelf"
    old = _book(folder / f"Mossflower_{asin}.m4b", b"old")
    _book(folder / "Redwall 01.mp3", b"redwall audio")
    absmeta.write_sidecars(folder, dict(MOSS_WITH_SUMMARY, asin="B000000002", title="Redwall"))
    monkeypatch.setattr(organizer, "tag_asin", lambda p: asin if p == old else None)
    before = _snapshot(lib)

    log = organizer.apply_plan(entries, lib, None, write_cover=True, copy=False, replace=True)
    assert _snapshot(lib) == before and src.read_bytes() == b"fresh"
    assert len(log) == 1 and log[0].startswith(organizer.WARNED) and "shares a folder with other books" in log[0]


def test_replace_leaves_a_copy_whose_folder_has_a_subfolder(tmp_path, monkeypatch):
    src = _book(tmp_path / "in" / "Mossflower.m4b", b"fresh")
    asin = MOSS_WITH_SUMMARY["asin"]
    entries = organizer.plan({asin: MOSS_WITH_SUMMARY}, {src: asin}, {})
    lib = tmp_path / "lib"
    old = _book(lib / entries[0].author / "Mossflower.m4b", b"old")
    _book(lib / entries[0].author / "Redwall" / "01.mp3", b"redwall audio")
    monkeypatch.setattr(organizer, "tag_asin", lambda p: asin if p == old else None)
    before = _snapshot(lib)

    log = organizer.apply_plan(entries, lib, None, write_cover=True, copy=False, replace=True)
    assert _snapshot(lib) == before and src.read_bytes() == b"fresh"
    assert len(log) == 1 and log[0].startswith(organizer.WARNED) and "shares a folder with other books" in log[0]


def test_a_renamed_book_in_the_folder_sends_another_book_to_the_asin_rung(tmp_path, monkeypatch):
    # review stacks-round1 #1: another book's .m4b under a name of its own,
    # with no sidecars, made the folder look free, and the two books merged
    lib = tmp_path / "lib"
    src = _book(tmp_path / "in.m4b", b"new")
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    other = _book(lib / entries[0].dir / "renamed by user.m4b", b"other")
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B000000002" if p == other else None)

    organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)

    assert sorted(p.name for p in other.parent.iterdir()) == ["renamed by user.m4b"]
    assert entries[0].why == "asin (folder taken)"
    assert (lib / entries[0].dir / entries[0].m4b_name).read_bytes() == b"new"


def test_an_unidentified_file_beside_the_book_skips_the_folder_too(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    src = _book(tmp_path / "in.m4b", b"new")
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    have = _book(lib / entries[0].dir / entries[0].m4b_name, b"have")
    _book(have.parent / "bonus.m4b", b"?")
    _book(lib / entries[0].author / f"{entries[0].book} [{MOSS['asin']}]" / "x.m4b", b"?")
    monkeypatch.setattr(organizer, "file_asin", lambda p: MOSS["asin"] if p == have else None)

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)

    assert log == [f"{organizer.SKIPPED}{lib / entries[0].dir / entries[0].m4b_name}"]
    assert not (have.parent / "audible.json").exists() and src.exists()


@pytest.mark.parametrize("replace", [False, True], ids=["organize", "redownload"])
def test_the_same_book_under_another_name_is_skipped_not_filed_twice(tmp_path, monkeypatch, replace):
    # review follow-up: the folder's sidecars name this book and its one .m4b
    # has no ASIN, so it is this book already; an [ASIN] copy would show twice
    lib = tmp_path / "lib"
    src = _book(tmp_path / "in.m4b", b"new")
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    folder = lib / entries[0].dir
    _book(folder / "renamed by user.m4b", b"have")
    (folder / absmeta.RAW_FILENAME).write_text(json.dumps({"asin": MOSS["asin"]}))
    monkeypatch.setattr(organizer, "file_asin", lambda p: None)

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=False, replace=replace)

    assert len(log) == 1 and log[0].startswith(f"{organizer.STRAY}{folder}")
    assert log[0] in organizer.problems(log) and organizer.skipped_count(log) == 1
    assert sorted(p.name for p in lib.rglob("*") if p.is_file()) == [absmeta.RAW_FILENAME, "renamed by user.m4b"]
    assert src.exists()


def test_a_tagged_other_book_beside_a_matching_sidecar_still_takes_the_folder(tmp_path, monkeypatch):
    # the sidecar alone never makes a folder this book's: a file there with
    # another ASIN is another book, so this one goes to its [ASIN] folder
    lib = tmp_path / "lib"
    src = _book(tmp_path / "in.m4b", b"new")
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    folder = lib / entries[0].dir
    other = _book(folder / "other.m4b", b"other")
    (folder / absmeta.RAW_FILENAME).write_text(json.dumps({"asin": MOSS["asin"]}))
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B000000002" if p == other else None)

    organizer.apply_plan(entries, lib, None, write_cover=False, copy=False)

    assert entries[0].why == "asin (folder taken)"
    assert (lib / entries[0].dir / entries[0].m4b_name).read_bytes() == b"new"


def test_load_aliases_keeps_only_name_pairs(tmp_path):
    path = tmp_path / "author_aliases.json"
    assert organizer.load_aliases(path) == ({}, [])
    path.write_text(json.dumps({"J. Smith": "John Smith", "n": 5, "l": ["x"], "blank": " ", "e": None}))
    assert organizer.load_aliases(path) == ({"J. Smith": "John Smith"}, ["n", "l", "blank", "e"])


@pytest.mark.parametrize("content", [b"{not json", b"[]", b"\xff\xfe", b'"x"'])
def test_load_aliases_refuses_a_file_that_isnt_an_object(tmp_path, content):
    path = tmp_path / "author_aliases.json"
    path.write_bytes(content)
    with pytest.raises(organizer.AliasFileError):
        organizer.load_aliases(path)


def test_load_aliases_refuses_a_symlink(tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_text('{"a": "b"}')
    (tmp_path / "author_aliases.json").symlink_to(real)
    with pytest.raises(organizer.AliasFileError):
        organizer.load_aliases(tmp_path / "author_aliases.json")


def test_apply_plan_reports_a_folder_left_with_only_sidecars(tmp_path):
    """A newer sanitize can name a book's folder differently (a trailing "."
    is now stripped): the .m4b moves to the new folder and the old one keeps
    only its sidecars. Report that folder; never delete it."""
    from stacks.organizer import apply_plan

    item = _item("B000000001", "Dracula")
    out = tmp_path / "out"
    old = out / "Bram Stoker" / "Bram Stoker - Dracula."
    old.mkdir(parents=True)
    src = old / "Bram Stoker - Dracula..m4b"
    src.write_bytes(b"not really an m4b")
    absmeta.write_sidecars(old, item)
    (old / "cover.jpg").write_bytes(b"jpg")
    entries = plan({"B000000001": item}, {src: "B000000001"}, {})
    assert entries[0].book == "Bram Stoker - Dracula"

    log = apply_plan(entries, out, pdf_dir=None, write_cover=False, copy=False)

    leftover = [line for line in log if line.startswith(organizer.WARNED) and str(old) in line]
    assert len(leftover) == 1 and "only stacks' sidecars" in leftover[0]
    assert leftover[0] in organizer.problems(log) and not organizer.failures(log)
    assert (old / absmeta.RAW_FILENAME).is_file()  # reported, not deleted


def test_apply_plan_does_not_report_a_source_folder_with_other_files(tmp_path):
    from stacks.organizer import apply_plan

    item = _item("B000000001", "Dracula")
    out = tmp_path / "out"
    old = out / "Bram Stoker" / "Bram Stoker - Dracula."
    old.mkdir(parents=True)
    src = old / "d.m4b"
    src.write_bytes(b"x")
    absmeta.write_sidecars(old, item)
    (old / "notes.txt").write_text("mine")
    entries = plan({"B000000001": item}, {src: "B000000001"}, {})

    log = apply_plan(entries, out, pdf_dir=None, write_cover=False, copy=False)

    assert not [line for line in log if str(old) in line and line.startswith(organizer.WARNED)]
