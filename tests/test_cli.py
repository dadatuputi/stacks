"""Tests for cli.py: the Typer commands, their options and exit codes."""

import json
from pathlib import Path

import pytest
from conftest import needs_symlinks
from typer.testing import CliRunner

from stacks import absmeta, api, auth as auth_mod, catalog, cli, config, interactive, matcher, organizer, tagger
from stacks.downloader import DownloadResult


def test_download_uses_settings_defaults_and_expands_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    config.settings_file().write_text(
        '{"download_dir": "~/Books", "workers": 1, "quality": "normal", '
        '"auto_organize": true, "auto_enrich": false, "fetch_pdfs": false}'
    )
    monkeypatch.setattr(
        catalog, "load_cached_items", lambda: [{"asin": "B000000001", "title": "One", "authors": [{"name": "A"}]}]
    )

    class _S:
        def __enter__(self):
            return (None, None)

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cli, "open_session", lambda profile: _S())
    got = {}
    monkeypatch.setattr(
        interactive, "run_downloads", lambda *a, **k: got.update(args=a, kw=k) or interactive.DownloadRun()
    )
    result = CliRunner().invoke(cli.app, ["download", "B000000001"])
    assert result.exit_code == 0, result.output
    _, _, _, dest, quality, workers, enrich, organize, pdfs = got["args"]
    assert dest == home / "Books" and dest.is_dir()
    assert (quality, workers, enrich, organize, pdfs) == ("normal", 1, False, True, False)


def test_enrich_continues_past_a_file_that_fails(tmp_path, monkeypatch):
    for n in ("a", "b", "c"):
        (tmp_path / f"{n}.m4b").write_bytes(b"x")
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [{"asin": "B000000001", "title": "T"}])
    monkeypatch.setattr(
        matcher, "match_file", lambda f, a, t: matcher.MatchResult({"asin": "B000000001", "title": "T"}, "asin")
    )
    stamped = []

    def stamp(f, item, opts):
        if f.name == "b.m4b":
            raise PermissionError(13, "read-only")
        stamped.append(f.name)
        return ["title"]

    monkeypatch.setattr(tagger, "stamp", stamp)
    result = CliRunner().invoke(cli.app, ["enrich", str(tmp_path)])
    assert result.exit_code == 1, result.output  # scripts can see the failure
    assert stamped == ["a.m4b", "c.m4b"]
    assert "couldn't be tagged" in result.output


def test_cli_profile_option_selects_the_cache(home, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        catalog, "load_cached_items", lambda: seen.setdefault("path", config.library_cache_file()) and []
    )
    CliRunner().invoke(cli.app, ["--profile", "spouse", "library", "list"])
    assert "profile-spouse" in str(seen["path"])


def test_tracebacks_do_not_show_locals():
    assert cli.app.pretty_exceptions_show_locals is False


def test_cli_rejects_a_path_like_profile(home):
    result = CliRunner().invoke(cli.app, ["--profile", "../x", "library", "list"])
    assert result.exit_code == 2 and "invalid profile name" in result.output


def test_autherror_from_a_command_is_a_message(home, monkeypatch, capsys):
    import sys

    def boom(*a, **k):
        raise auth_mod.AuthError("couldn't open auth-default.json (wrong password?)")

    # Raise from inside a real command so the real Typer app's handling is used.
    monkeypatch.setattr(cli, "open_session", boom)
    monkeypatch.setattr(sys, "argv", ["stacks", "library", "sync"])
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert ei.value.code == 1
    out = capsys.readouterr()
    assert "wrong password" in out.out + out.err
    assert "Traceback" not in out.out + out.err


def test_download_refuses_ambiguous_exact_titles(monkeypatch, tmp_path):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    items = [
        {"asin": "B000000001", "title": "Dune", "authors": [{"name": "A"}]},
        {"asin": "B000000002", "title": "Dune", "authors": [{"name": "A"}]},
    ]
    monkeypatch.setattr(catalog, "load_cached_items", lambda: items)
    monkeypatch.setattr(cli, "open_session", lambda profile: pytest.fail("should not reach a download"))
    result = CliRunner().invoke(cli.app, ["download", "dune", "--out", str(tmp_path / "o")])
    assert result.exit_code == 1
    assert "no single exact one" in result.output and "B000000001" in result.output and "B000000002" in result.output


MOSS_WITH_SUMMARY = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "release_date": "2004-10-29",
    "publisher_summary": "<p>Martin &amp; friends</p>",
    "product_images": {"500": "https://example.invalid/c.jpg"},
}


def _meta(book):
    return json.loads((book / "metadata.json").read_text())


def _library(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [MOSS_WITH_SUMMARY])
    folder = tmp_path / "lib" / "Brian Jacques" / "Brian Jacques - Mossflower"
    folder.mkdir(parents=True)
    (folder / f"Mossflower_{MOSS_WITH_SUMMARY['asin']}.m4b").write_bytes(b"x")
    (folder / "metadata.json").write_text('{"title": "hand-edited"}')
    return folder


def test_cli_metadata_keeps_edits_unless_force(tmp_path, monkeypatch):
    folder = _library(tmp_path, monkeypatch)
    r = CliRunner().invoke(cli.app, ["metadata", str(tmp_path / "lib")])
    assert r.exit_code == 0, r.output
    assert "differ from what stacks last wrote" in r.output and "--force" in r.output
    assert _meta(folder) == {"title": "hand-edited"}

    r = CliRunner().invoke(cli.app, ["metadata", "--force", str(tmp_path / "lib")])
    assert r.exit_code == 0, r.output
    assert _meta(folder)["title"] == "Mossflower"


def test_cli_organize_shows_kept_lines_and_takes_force(tmp_path, monkeypatch):
    folder = _library(tmp_path, monkeypatch)
    inbox = tmp_path / "in"
    inbox.mkdir()
    (inbox / f"Mossflower_{MOSS_WITH_SUMMARY['asin']}.m4b").write_bytes(b"x")
    args = ["organize", str(inbox), "--out", str(tmp_path / "lib"), "--apply", "--copy", "--no-cover-file"]

    r = CliRunner().invoke(cli.app, args)
    assert r.exit_code == 0, r.output
    assert "KEPT" in r.output and _meta(folder) == {"title": "hand-edited"}

    r = CliRunner().invoke(cli.app, [*args, "--force"])
    assert r.exit_code == 0, r.output
    assert "KEPT" not in r.output and _meta(folder)["title"] == "Mossflower"


def _failing_sidecars(monkeypatch, bad_folder_name):
    real = absmeta.write_sidecars

    def write(folder, item, force=False):
        if folder.name == bad_folder_name:
            raise PermissionError(13, "Permission denied")
        return real(folder, item, force=force)

    monkeypatch.setattr(absmeta, "write_sidecars", write)


def test_cli_metadata_warns_about_a_failed_folder(tmp_path, monkeypatch):
    folder = _library(tmp_path, monkeypatch)
    _failing_sidecars(monkeypatch, folder.name)
    r = CliRunner().invoke(cli.app, ["metadata", str(tmp_path / "lib")])
    assert r.exit_code == 1, r.output
    assert "couldn't write sidecars" in r.output and "Permission denied" in r.output


def test_cli_organize_shows_skipped_books_and_does_not_count_them(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [MOSS_WITH_SUMMARY])
    inbox = tmp_path / "in"
    inbox.mkdir()
    (inbox / f"Mossflower_{MOSS_WITH_SUMMARY['asin']}.m4b").write_bytes(b"x")
    # both the book's folder and its [ASIN] fallback hold another book
    monkeypatch.setattr(organizer, "_taken", lambda d, dest, asin: True)
    r = CliRunner().invoke(
        cli.app, ["organize", str(inbox), "--out", str(tmp_path / "lib"), "--apply", "--copy", "--no-cover-file"]
    )
    assert r.exit_code == 0, r.output
    assert "destination holds another book" in r.output
    assert "organized 0 book(s)" in r.output


@needs_symlinks
def test_cli_organize_skips_a_symlinked_book_and_says_so(tmp_path, monkeypatch):
    """organize moved the link itself, so a relative one dangled in the
    library while the run counted the book as organized."""
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    other = {"asin": "B000000009", "title": "Other", "authors": [{"name": "A"}]}
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [MOSS_WITH_SUMMARY, other])
    store = tmp_path / "store"
    store.mkdir()
    (store / "d.m4b").write_bytes(b"x")
    inbox = tmp_path / "in"
    inbox.mkdir()
    link = inbox / f"Mossflower_{MOSS_WITH_SUMMARY['asin']}.m4b"
    link.symlink_to(Path("..") / "store" / "d.m4b")
    (inbox / f"Other_{other['asin']}.m4b").write_bytes(b"x")
    r = CliRunner().invoke(cli.app, ["organize", str(inbox), "--out", str(tmp_path / "lib"), "--apply"])
    assert r.exit_code == 0, r.output
    text = " ".join(r.output.split())
    assert f"1 skipped: {link.name}: symlink, not followed: organize the folder holding the file it points to" in text
    assert "organized 1 book(s)" in text
    assert link.is_symlink() and (store / "d.m4b").exists()
    placed = sorted(p.relative_to(tmp_path / "lib").as_posix() for p in (tmp_path / "lib").rglob("*.m4b"))
    assert placed == ["A/A - Other/A - Other.m4b"]


EVIL = "Evil [/i] [bold]Book\x1b[2J\x9b31m"


class _Session:
    def __enter__(self):
        return (None, None)

    def __exit__(self, *a):
        return False


def _items():
    return [
        {"asin": "B000000001", "title": "One", "authors": [{"name": "A"}]},
        {"asin": "B000000002", "title": EVIL, "authors": [{"name": EVIL}], "pdf_url": "https://x/p.pdf"},
    ]


def _no_raw_controls(out: str) -> None:
    assert "\x1b" not in out and "\x9b" not in out


def test_library_list_shows_metadata_literally(monkeypatch):
    monkeypatch.setattr(catalog, "load_cached_items", _items)
    r = CliRunner().invoke(cli.app, ["library", "list"])
    assert r.exit_code == 0, r.output
    _no_raw_controls(r.output)
    assert "[/i]" in r.output


def _download_cli(monkeypatch, results, step_failures=()):
    monkeypatch.setattr(catalog, "load_cached_items", _items)
    monkeypatch.setattr(cli, "open_session", lambda profile: _Session())
    got = {}

    def fake(*a, **k):
        got.update(args=a, kw=k)
        return interactive.DownloadRun(list(results), list(step_failures))

    monkeypatch.setattr(interactive, "run_downloads", fake)
    return got


def test_download_exits_nonzero_when_a_download_failed(monkeypatch):
    _download_cli(monkeypatch, [DownloadResult("B000000001", "One", None, False, "boom")])
    assert CliRunner().invoke(cli.app, ["download", "B000000001"]).exit_code == 1


def test_download_exits_zero_when_all_ok(monkeypatch):
    _download_cli(monkeypatch, [DownloadResult("B000000001", "One", Path("x"), True)])
    assert CliRunner().invoke(cli.app, ["download", "B000000001"]).exit_code == 0


def test_pdfs_prints_reasons_and_exits_nonzero(monkeypatch, tmp_path):
    monkeypatch.setattr(catalog, "load_cached_items", _items)
    monkeypatch.setattr(cli, "open_session", lambda profile: _Session())
    monkeypatch.setattr(api, "fetch_companion_pdf", lambda auth, item, dest: (False, "HTTP 403 [x]\x1b[2J"))
    r = CliRunner().invoke(cli.app, ["pdfs", "--out", str(tmp_path / "p")])
    assert r.exit_code == 1
    _no_raw_controls(r.output)
    assert "HTTP 403 [x]" in r.output and "0/1" in r.output and "✓" not in r.output


def test_quality_is_an_enum_choice(monkeypatch):
    got = _download_cli(monkeypatch, [])
    r = CliRunner().invoke(cli.app, ["download", "B000000001", "--quality", "NORMAL"])
    assert r.exit_code == 0, r.output
    assert got["args"][4] == "normal"
    assert CliRunner().invoke(cli.app, ["download", "B000000001", "--quality", "ultra"]).exit_code == 2


@pytest.mark.parametrize(
    "args",
    [
        ["enrich", "/does/not/exist"],
        ["organize", "/does/not/exist"],
        ["metadata", "/does/not/exist"],
        ["audit", "/does/not/exist"],
        ["library", "list", "--limit", "-1"],
        ["auth", "import", "/does/not/exist"],
    ],
)
def test_typer_rejects_bad_arguments(args):
    assert CliRunner().invoke(cli.app, args).exit_code == 2


def test_cover_size_is_bounded(tmp_path):
    for size in ("5", "100000"):
        assert CliRunner().invoke(cli.app, ["enrich", str(tmp_path), "--cover-size", size]).exit_code == 2


def test_enrich_rejects_a_file_as_folder(tmp_path):
    f = tmp_path / "x.m4b"
    f.write_bytes(b"")
    assert CliRunner().invoke(cli.app, ["enrich", str(f)]).exit_code == 2


def test_lowercase_asin_is_upper_cased(monkeypatch):
    got = _download_cli(monkeypatch, [])
    r = CliRunner().invoke(cli.app, ["download", "b000000001"])
    assert r.exit_code == 0, r.output
    assert [i["asin"] for i in got["args"][2]] == ["B000000001"]


def test_unknown_asin_suggests_a_sync(monkeypatch):
    got = _download_cli(monkeypatch, [])
    r = CliRunner().invoke(cli.app, ["download", "B0ZZZZZZZZ"])
    assert r.exit_code == 1 and "args" not in got
    assert "B0ZZZZZZZZ" in r.output and "stacks library sync" in r.output


def test_version_flag():
    from stacks import __version__

    r = CliRunner().invoke(cli.app, ["--version"])
    assert r.exit_code == 0 and r.output == f"stacks {__version__}\n"


def test_organize_defaults_to_src_library(monkeypatch, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.m4b").write_bytes(b"")
    monkeypatch.setattr(catalog, "load_cached_items", _items)
    monkeypatch.setattr(organizer, "file_asin", lambda p: "B000000001")
    got = {}
    monkeypatch.setattr(organizer, "apply_plan", lambda entries, out, *a, **k: got.setdefault("out", out) and [])
    r = CliRunner().invoke(cli.app, ["organize", str(src), "--apply"])
    assert r.exit_code == 0, r.output
    assert got["out"] == src / "Library"
    assert "PATH/Library" in CliRunner().invoke(cli.app, ["organize", "--help"]).output


@pytest.mark.parametrize(
    "status,code",
    [
        ({"profile": "default", "signed_in": False, "locked": True, "path": "/x", "error": "bad password"}, 1),
        ({"profile": "default", "signed_in": True, "path": "/x", "name": "n", "locale": "us"}, 0),
        ({"profile": "default", "signed_in": False, "path": "/x"}, 0),
    ],
)
def test_auth_status_exits_one_when_the_login_cant_be_opened(monkeypatch, status, code):
    monkeypatch.setattr(cli.auth_mod, "status", lambda profile: status)
    assert CliRunner().invoke(cli.app, ["auth", "status"]).exit_code == code


def test_enrich_help_says_files_are_edited_in_place():
    out = " ".join(CliRunner().invoke(cli.app, ["enrich", "--help"]).output.split())
    assert "edited in place" in out and "back up" in out


def test_missing_ffprobe_is_a_clean_error_not_a_crash(monkeypatch, capsys):
    import sys

    from stacks import cli, downloader

    def boom(*a, **k):
        raise downloader.DownloadError("ffprobe not found on PATH")

    monkeypatch.setattr(cli, "app", boom)
    monkeypatch.setattr(sys, "argv", ["stacks"])
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert ei.value.code == 1
    out = capsys.readouterr()
    text = out.out + out.err
    assert "ffprobe not found" in text and "unexpected error" not in text


def test_cli_metadata_on_a_single_book_folder(tmp_path, monkeypatch):
    """`stacks metadata Lib/Author/Author - Title` wrote nothing and exited 1."""
    folder = _library(tmp_path, monkeypatch)
    (folder / "metadata.json").unlink()
    r = CliRunner().invoke(cli.app, ["metadata", str(folder)])
    assert r.exit_code == 0, r.output
    assert _meta(folder)["title"] == "Mossflower"


def test_download_exits_one_cleanly_when_ffprobe_is_missing(tmp_path, monkeypatch, capsys):
    """A real `stacks download`, only the network stubbed: download_many's
    ffmpeg/ffprobe check refuses the batch, and main() turns that into a
    message and exit 1, not a traceback."""
    import shutil
    import sys

    from stacks import downloader

    monkeypatch.setattr(catalog, "load_cached_items", _items)
    monkeypatch.setattr(cli, "open_session", lambda profile: _Session())
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None if name == "ffprobe" else real_which(name, *a, **k))
    monkeypatch.setattr(downloader, "download_one", lambda *a, **k: pytest.fail("a download was attempted"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "stacks",
            "download",
            "B000000001",
            "--out",
            str(tmp_path / "out"),
            "--no-enrich",
            "--no-organize",
            "--no-pdfs",
        ],
    )
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert ei.value.code == 1
    out = capsys.readouterr()
    text = " ".join((out.out + out.err).split())
    assert "ffprobe" in text and "not on your PATH" in text
    assert "unexpected error" not in text and "Traceback" not in text


def test_auth_import_says_the_source_file_still_holds_the_login(tmp_path, monkeypatch):
    src = tmp_path / "auth.txt"
    src.write_text("{}")
    monkeypatch.setattr(auth_mod, "import_file", lambda *a, **k: object())
    r = CliRunner().invoke(cli.app, ["auth", "import", str(src), "--no-encrypt"])
    assert r.exit_code == 0, r.output
    out = " ".join(r.output.split())
    assert "still exists" in out and "auth.txt" in out
    assert src.exists()  # warned about, never deleted


@pytest.mark.parametrize("value", ["0", "-1", "17", "400"])
def test_workers_out_of_range_is_refused(value):
    # 0 used to mean "use settings.json" through a falsy fallback
    assert CliRunner().invoke(cli.app, ["download", "B000000001", "--workers", value]).exit_code == 2


def _moss_inbox(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [MOSS_WITH_SUMMARY])
    inbox = tmp_path / "in"
    inbox.mkdir()
    (inbox / f"Mossflower_{MOSS_WITH_SUMMARY['asin']}.m4b").write_bytes(b"x")
    return inbox


def test_cli_organize_reports_a_bad_alias_file_as_an_error(tmp_path, monkeypatch):
    inbox = _moss_inbox(tmp_path, monkeypatch)
    (inbox / "author_aliases.json").write_text("{not json")
    r = CliRunner().invoke(cli.app, ["organize", str(inbox)])
    assert r.exit_code == 1, r.output
    assert "not a JSON object of author names" in " ".join(r.output.split()) and "unexpected" not in r.output


def test_cli_organize_ignores_alias_entries_that_arent_names(tmp_path, monkeypatch):
    inbox = _moss_inbox(tmp_path, monkeypatch)
    (inbox / "author_aliases.json").write_text(json.dumps({"Brian Jacques": "B. Jacques", "x": 5}))
    r = CliRunner().invoke(cli.app, ["organize", str(inbox)])
    assert r.exit_code == 0, r.output
    assert "ignored 1 author alias(es)" in r.output and "B. Jacques" in r.output


def test_cli_organize_places_pdfs_from_the_folder_given(tmp_path, monkeypatch):
    # review stacks-round1 #11: PDFs saved with `stacks pdfs --out DIR`
    inbox = _moss_inbox(tmp_path, monkeypatch)
    pdfs = tmp_path / "pdfs"
    pdfs.mkdir()
    (pdfs / f"{MOSS_WITH_SUMMARY['asin']}.pdf").write_bytes(b"%PDF-1.4")
    lib = tmp_path / "lib"
    r = CliRunner().invoke(
        cli.app, ["organize", str(inbox), "--out", str(lib), "--apply", "--no-cover-file", "--pdfs", str(pdfs)]
    )
    assert r.exit_code == 0, r.output
    assert [p.read_bytes() for p in lib.rglob("*.pdf")] == [b"%PDF-1.4"]
