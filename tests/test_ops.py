"""ops.py: the one implementation of each operation the CLI and the menu
share, and the shared renderers both front ends print it with."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from stacks import api, auth as auth_mod, catalog, cli, interactive, matcher, ops, organizer, tagger, ui, utils

BOOK = {"asin": "B000000001", "title": "One", "authors": [{"name": "A"}], "pdf_url": "https://x/one.pdf"}
OTHER = {"asin": "B000000002", "title": "Two", "authors": [{"name": "B"}]}


def _files(tmp_path, *names):
    d = tmp_path / "in"
    d.mkdir(exist_ok=True)
    for n in names:
        (d / n).write_bytes(b"x")
    return d


def test_enrich_counts_matches_misses_and_failures(tmp_path, monkeypatch):
    d = _files(tmp_path, "good.m4b", "broken.m4b", "stranger.m4b")
    by_name = {"good.m4b": BOOK, "broken.m4b": OTHER}
    monkeypatch.setattr(
        matcher,
        "match_file",
        lambda f, *a: matcher.MatchResult(by_name.get(f.name), "title" if f.name in by_name else "no title match"),
    )

    def stamp(f, item, opts):
        if f.name == "broken.m4b":
            raise OSError("read-only file system")
        return ["title", "cover"]

    monkeypatch.setattr(tagger, "stamp", stamp)
    ticks = []
    result = ops.enrich(utils.m4b_files(d), [BOOK, OTHER], tagger.TagOptions(), on_item=lambda: ticks.append(1))
    assert len(ticks) == 3 and result.matched == 2
    assert [r.file.name for r in result.failed] == ["broken.m4b"]
    assert [(r.file.name, r.how) for r in result.unmatched] == [("stranger.m4b", "no title match")]
    assert [r.changes for r in result.rows if r.file.name == "good.m4b"] == [["title", "cover"]]


def test_plan_organize_splits_matched_from_unmatched(tmp_path, monkeypatch):
    d = _files(tmp_path, "a.m4b", "b.m4b", "c.m4b")
    asins = {"a.m4b": BOOK["asin"], "b.m4b": "B0NOTMINE0"}
    monkeypatch.setattr(organizer, "file_asin", lambda p: asins.get(p.name))
    planned = ops.plan_organize(utils.m4b_files(d), [BOOK], {})
    assert [e.asin for e in planned.entries] == [BOOK["asin"]]
    assert [p.name for p in planned.unmatched] == ["b.m4b", "c.m4b"]
    assert ops.plan_organize([], [BOOK], {}).entries == []


def test_fetch_pdfs_counts_each_outcome(tmp_path, monkeypatch):
    bad = {**OTHER, "pdf_url": "https://x/two.pdf"}
    monkeypatch.setattr(
        api,
        "fetch_companion_pdf",
        lambda auth, item, dest: (True, "downloaded") if item is BOOK else (False, "HTTP 500"),
    )
    result = ops.fetch_pdfs(None, [BOOK, bad, {"asin": "B000000003", "title": "None"}], tmp_path / "pdfs")
    assert (result.fetched, result.none, result.failed, result.tried) == (1, 1, [("Two", "HTTP 500")], 2)
    assert (tmp_path / "pdfs").is_dir()


class _Ask:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


def _menu_answers(monkeypatch, texts, confirms):
    """Answer the questionary prompts; None is a Ctrl-C."""
    texts, confirms = iter(texts), iter(confirms)
    monkeypatch.setattr(interactive.questionary, "text", lambda *a, **k: _Ask(next(texts)))
    monkeypatch.setattr(interactive.questionary, "confirm", lambda *a, **k: _Ask(next(confirms)))


def test_menu_enrich_lists_unmatched_files_like_the_cli(tmp_path, monkeypatch, capsys):
    """The menu used to print only a count of unmatched files."""
    d = _files(tmp_path, "stranger.m4b")
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [BOOK])
    monkeypatch.setattr(matcher, "match_file", lambda *a: matcher.MatchResult(None, "no title match for 'X'"))
    _menu_answers(monkeypatch, [str(d)], [False, False])
    interactive._menu_enrich(interactive.Settings())
    menu = " ".join(capsys.readouterr().out.split())
    r = CliRunner().invoke(cli.app, ["enrich", str(d)])
    out = " ".join(r.output.split())
    for text in (menu, out):
        assert "1 unmatched:" in text and "stranger.m4b: no title match for 'X'" in text


def test_enrich_reaches_books_in_an_organized_library(tmp_path, monkeypatch):
    """enrich listed only the folder's top level, so it found nothing in an
    Author/Title/ library (where old PURCHASE_DATE atoms need removing)."""
    lib = tmp_path / "Lib"
    book = lib / "Ann Author" / "Ann Author - Book" / "Ann Author - Book.m4b"
    book.parent.mkdir(parents=True)
    book.write_bytes(b"x")
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [BOOK])
    monkeypatch.setattr(matcher, "match_file", lambda *a: matcher.MatchResult(BOOK, "asin-tag"))
    stamped = []
    monkeypatch.setattr(tagger, "stamp", lambda f, item, opts: stamped.append(f) or [])
    r = CliRunner().invoke(cli.app, ["enrich", str(lib)])
    assert r.exit_code == 0, r.output
    _menu_answers(monkeypatch, [str(lib)], [False, False])
    interactive._menu_enrich(interactive.Settings())
    assert stamped == [book, book]


def test_organize_summary_is_an_error_when_sidecars_fail(tmp_path, monkeypatch, capsys):
    """The CLI printed a ✓ summary and then exited 1; it now says ✗, as the menu did."""
    d = _files(tmp_path, "a.m4b")
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [BOOK])
    monkeypatch.setattr(organizer, "file_asin", lambda p: BOOK["asin"])
    monkeypatch.setattr(organizer, "apply_plan", lambda *a, **k: [f"{organizer.FAILED}/lib/A: couldn't write"])
    r = CliRunner().invoke(cli.app, ["organize", str(d), "--apply"])
    assert r.exit_code == 1 and "✗ organized 1 book(s)" in r.output and "✓ organized" not in r.output


def test_menu_import_is_one_flow_for_first_run_and_account(tmp_path, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(auth_mod, "import_file", lambda path, profile, dest_password=None: seen.append((path, profile)))
    _menu_answers(monkeypatch, [str(tmp_path / "auth.txt")], [False])
    assert interactive._menu_import("p") is True
    assert seen == [(tmp_path / "auth.txt", "p")]
    assert "imported" in capsys.readouterr().out
    _menu_answers(monkeypatch, [""], [])
    assert interactive._menu_import("p") is False
    _menu_answers(monkeypatch, [str(tmp_path / "auth.txt")], [None])
    with pytest.raises(KeyboardInterrupt):
        interactive._menu_import("p")
    assert len(seen) == 1


def test_metadata_renderer_names_the_files_it_kept(tmp_path, capsys):
    kept = [tmp_path / f"b{i}" / "metadata.json" for i in range(7)]
    result = ops.MetadataResult(targets=[(tmp_path, BOOK)], unmatched=[], mixed=[], written=1, kept=kept)
    ui.render_metadata(result, tmp_path, kept_hint="use --force to replace", enrich_hint="run enrich first")
    out = " ".join(capsys.readouterr().out.split())
    assert "7 metadata.json file(s)" in out and "use --force to replace" in out and "(+2 more)" in out
    assert str(Path("b0") / "metadata.json") in out


def test_metadata_renderer_says_a_book_folder_with_subfolders_is_skipped(tmp_path, capsys):
    result = ops.MetadataResult(targets=[], unmatched=[], mixed=[tmp_path], written=0, kept=[])
    ui.render_metadata(result, tmp_path, kept_hint="use --force to replace", enrich_hint="run enrich first")
    out = " ".join(capsys.readouterr().out.split())
    assert "skipped 1 folder(s)" in out and "Extras/ subfolder" in out and "unmatched .m4b" in out


def test_every_book_listing_skips_appledouble_and_takes_any_case(tmp_path, monkeypatch):
    """utils.m4b_files picked up macOS's ._Book.m4b companions and ignored
    Book.M4B; every listing of books now goes through utils.m4b_files."""
    from stacks import audit, utils

    for name in [
        "a.m4b",
        "B.M4B",
        "._a.m4b",
        ".hidden.m4b",
        "notes.txt",
        "Author/Book/c_B000000003.M4b",
        "Author/Book/._c_B000000003.M4b",
        ".stacks-x/d.m4b",
    ]:
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    (tmp_path / "folder.m4b").mkdir()
    assert [p.name for p in utils.m4b_files(tmp_path)] == ["B.M4B", "a.m4b"]
    deep = ["c_B000000003.M4b", "B.M4B", "a.m4b"]
    assert [p.name for p in utils.m4b_files(tmp_path, recursive=True)] == deep
    monkeypatch.setattr(audit, "inspect", lambda p: {"file": p.name})
    assert [r["file"] for r in audit.audit_dir(tmp_path)] == deep
    monkeypatch.setattr(organizer, "tag_asin", lambda p: None)
    assert organizer.asins_on_disk([tmp_path]) == {"B000000003": tmp_path / "Author/Book/c_B000000003.M4b"}
    targets, unmatched, _mixed = organizer.sidecar_targets(tmp_path, {"B000000003": BOOK})
    assert targets == [(tmp_path / "Author/Book", BOOK)]
    assert sorted(p.name for p in unmatched) == ["B.M4B", "a.m4b"]


def test_enrich_table_shows_paths_relative_to_the_folder(tmp_path, monkeypatch, capsys):
    """The table showed only file names, so two books with the same file name
    in different folders of a library looked like one."""
    lib = tmp_path / "Lib"
    for sub in ("A/One", "B/Two"):
        (lib / sub).mkdir(parents=True)
        (lib / sub / "book.m4b").write_bytes(b"x")
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [BOOK])
    monkeypatch.setattr(matcher, "match_file", lambda *a: matcher.MatchResult(None, "no title match"))
    monkeypatch.setattr(ui.console, "width", 200)
    r = CliRunner().invoke(cli.app, ["enrich", str(lib)])
    _menu_answers(monkeypatch, [str(lib)], [False, False])
    interactive._menu_enrich(interactive.Settings())
    for out in (r.output, capsys.readouterr().out):
        assert "A/One/book.m4b" in out and "B/Two/book.m4b" in out


def test_enrich_table_falls_back_to_the_name_outside_the_root(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ui.console, "width", 200)
    result = ops.EnrichResult([ops.EnrichRow(file=tmp_path / "x" / "book.m4b", how="no title match")])
    ui.render_enrich(result, dry_run=True, root=tmp_path / "elsewhere")
    out = capsys.readouterr().out
    assert "book.m4b" in out and "x/book.m4b" not in out


def test_enrich_table_keeps_the_end_of_a_long_path():
    long = Path("/lib") / ("Author " * 10) / ("Title " * 10) / "the-file.m4b"
    shown = ui._shown_path(long, Path("/lib"))
    assert len(shown) == 50 and shown.startswith("…") and shown.endswith("the-file.m4b")


def test_enrich_skips_a_symlinked_book_and_says_so(tmp_path, monkeypatch, capsys):
    """A link in a library folder made enrich retag its target, even a file
    outside the folder."""
    outside = tmp_path / "outside" / "mine.m4b"
    outside.parent.mkdir()
    outside.write_bytes(b"x")
    lib = tmp_path / "Lib"
    (lib / "sub").mkdir(parents=True)
    (lib / "sub" / "link.m4b").symlink_to(outside)
    (lib / "real.m4b").write_bytes(b"x")
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [BOOK])
    monkeypatch.setattr(matcher, "match_file", lambda *a: matcher.MatchResult(BOOK, "asin-tag"))
    stamped = []
    monkeypatch.setattr(tagger, "stamp", lambda f, item, opts: stamped.append(f) or [])
    monkeypatch.setattr(ui.console, "width", 200)

    r = CliRunner().invoke(cli.app, ["enrich", str(lib)])
    assert r.exit_code == 0, r.output
    _menu_answers(monkeypatch, [str(lib)], [False, False])
    interactive._menu_enrich(interactive.Settings())
    assert stamped == [lib / "real.m4b", lib / "real.m4b"]
    for out in (r.output, capsys.readouterr().out):
        text = " ".join(out.split())
        assert "1/1 matched" in text and "1 skipped:" in text
        assert "sub/link.m4b: symlink, not followed: run enrich on the folder holding the file it points to" in text
