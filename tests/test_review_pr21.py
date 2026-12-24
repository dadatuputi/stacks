"""PR 21 review follow-ups: legacy folders aren't duplicated, stacks' own
metadata.json is recognised by a recorded digest, --force, narrower
sanitize stripping, one atomic-write helper."""

import hashlib
import json
import types

import httpx
from typer.testing import CliRunner

from stacks import absmeta, api, catalog, cli, interactive, organizer, utils

MOSS = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "release_date": "2004-10-29",
    "publisher_summary": "<p>Martin &amp; friends</p>",
    "product_images": {"500": "https://example.invalid/c.jpg"},
}


def _meta(folder):
    return json.loads((folder / "metadata.json").read_text())


# --- 1. a folder organized before 2026-08-27 is migrated, not duplicated ----------

def test_legacy_organized_book_is_skipped_and_migrated_not_copied_again(tmp_path):
    lib = tmp_path / "lib"
    src = tmp_path / "downloads" / "Mossflower.m4b"
    src.parent.mkdir()
    src.write_bytes(b"new copy")
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    folder = lib / entries[0].dir
    folder.mkdir(parents=True)
    # the old layout: an .m4b with no ASIN tag and no _ASIN name, the raw
    # Audible dump as metadata.json, and no audible.json
    (folder / entries[0].m4b_name).write_bytes(b"old copy")
    (folder / "metadata.json").write_text(json.dumps(MOSS))

    log = organizer.apply_plan(entries, lib, None, write_cover=False, copy=True)

    assert log == [f"SKIP (exists, metadata refreshed): {folder / entries[0].m4b_name}"]
    assert [p.name for p in lib.iterdir()] == [entries[0].author]
    assert [p.name for p in (lib / entries[0].author).iterdir()] == [entries[0].book]
    assert (folder / entries[0].m4b_name).read_bytes() == b"old copy"
    assert _meta(folder)["authors"] == ["Brian Jacques"]  # ABS schema now
    assert json.loads((folder / "audible.json").read_text()) == MOSS


def test_metadata_json_asin_still_sends_another_edition_to_the_asin_rung(tmp_path):
    lib = tmp_path / "lib"
    src = tmp_path / "in.m4b"
    src.write_bytes(b"x")
    entries = organizer.plan({MOSS["asin"]: MOSS}, {src: MOSS["asin"]}, {})
    folder = lib / entries[0].dir
    folder.mkdir(parents=True)
    (folder / entries[0].m4b_name).write_bytes(b"other")
    (folder / "metadata.json").write_text(json.dumps(dict(MOSS, asin="B000000009")))

    organizer.apply_plan(entries, lib, None, write_cover=False, copy=True)
    assert entries[0].why == "asin (folder taken)"
    assert (lib / entries[0].dir / entries[0].m4b_name).read_bytes() == b"x"
    assert json.loads((folder / "metadata.json").read_text())["asin"] == "B000000009"


# --- 2a. digest of what stacks wrote --------------------------------------------

def test_digest_is_recorded_in_sha256sum_format(tmp_path):
    absmeta.write_sidecars(tmp_path, MOSS)
    digest, name = (tmp_path / absmeta.DIGEST_FILENAME).read_text().split()
    assert name == "metadata.json"
    assert digest == hashlib.sha256((tmp_path / "metadata.json").read_bytes()).hexdigest()


def test_own_file_is_refreshed_after_build_metadata_changes(tmp_path, monkeypatch):
    absmeta.write_sidecars(tmp_path, MOSS)
    real = absmeta.build_metadata
    monkeypatch.setattr(absmeta, "build_metadata", lambda item, chapters=None: dict(real(item), subtitle="new shape"))
    monkeypatch.setattr(absmeta, "_full_metadata", lambda item, chapters=None: {})
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is not None
    assert _meta(tmp_path)["subtitle"] == "new shape"


def test_edit_after_digest_is_kept_with_an_uncertain_reason(tmp_path):
    absmeta.write_sidecars(tmp_path, MOSS)
    (tmp_path / "metadata.json").write_text(json.dumps(dict(_meta(tmp_path), title="Mine")))
    r = absmeta.write_sidecars(tmp_path, MOSS)
    assert r.metadata is None
    assert r.kept == "differs from what stacks last wrote (edited in Audiobookshelf?) — kept; use --force to replace"
    assert _meta(tmp_path)["title"] == "Mine"


def test_older_stacks_output_without_digest_is_refreshed(tmp_path):
    # the Aug-27 stacks stripped the description differently, so today's
    # build doesn't reproduce it, and it wrote no digest
    old = dict(absmeta._full_metadata(MOSS), description="<p>Martin & friends</p>")
    (tmp_path / "audible.json").write_text(json.dumps(MOSS))
    (tmp_path / "metadata.json").write_text(json.dumps(old))
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is not None
    assert _meta(tmp_path)["description"] == "Martin & friends"
    assert (tmp_path / absmeta.DIGEST_FILENAME).exists()


def _abs_saved(item):
    """What Audiobookshelf's "store metadata with item" writes for a book."""
    m = absmeta._full_metadata(item)
    return {"tags": [], "chapters": [{"id": 0, "start": 0, "end": 10, "title": "One"}],
            **{k: v for k, v in m.items() if k != "tags"}, "explicit": False, "abridged": False}


def test_files_not_shaped_like_stacks_output_are_kept_without_a_digest(tmp_path):
    shaped = dict(absmeta.build_metadata(MOSS), title="Hand-edited")
    cases = {
        "abs-saved": _abs_saved(MOSS),
        "other book": dict(shaped, asin="B000000009"),
        "no asin": {k: v for k, v in shaped.items() if k != "asin"},
        "extra key": dict(shaped, rating=5),
        "wrong type": dict(shaped, explicit="yes"),
    }
    for why, meta in cases.items():
        (tmp_path / "metadata.json").write_text(json.dumps(meta))
        assert absmeta.write_sidecars(tmp_path, MOSS).metadata is None, why
        assert _meta(tmp_path) == meta, why

    # the same stacks-shaped file is ours only while no digest was recorded
    (tmp_path / "metadata.json").write_text(json.dumps(shaped))
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is not None
    (tmp_path / "metadata.json").write_text(json.dumps(shaped))
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is None


def test_malformed_digest_counts_as_none(tmp_path):
    (tmp_path / absmeta.DIGEST_FILENAME).write_text("not a digest\n")
    (tmp_path / "metadata.json").write_text(json.dumps(absmeta.build_metadata(MOSS)))
    assert absmeta.write_sidecars(tmp_path, MOSS).metadata is not None


# --- 2b. --force and the kept lines in the CLI ------------------------------------

def _library(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [MOSS])
    folder = tmp_path / "lib" / "Brian Jacques" / "Brian Jacques - Mossflower"
    folder.mkdir(parents=True)
    (folder / f"Mossflower_{MOSS['asin']}.m4b").write_bytes(b"x")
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
    (inbox / f"Mossflower_{MOSS['asin']}.m4b").write_bytes(b"x")
    args = ["organize", str(inbox), "--out", str(tmp_path / "lib"), "--apply", "--copy", "--no-cover-file"]

    r = CliRunner().invoke(cli.app, args)
    assert r.exit_code == 0, r.output
    assert "KEPT" in r.output and _meta(folder) == {"title": "hand-edited"}

    r = CliRunner().invoke(cli.app, args + ["--force"])
    assert r.exit_code == 0, r.output
    assert "KEPT" not in r.output and _meta(folder)["title"] == "Mossflower"


def test_menu_metadata_asks_before_forcing(tmp_path, monkeypatch):
    folder = _library(tmp_path, monkeypatch)
    monkeypatch.setattr(interactive, "_text", lambda *a, **k: str(tmp_path / "lib"))
    answers = []
    monkeypatch.setattr(interactive, "_confirm", lambda msg, default=True: answers.append(msg) or False)
    interactive._menu_metadata("p")
    assert answers == [interactive._FORCE_PROMPT] and _meta(folder) == {"title": "hand-edited"}

    monkeypatch.setattr(interactive, "_confirm", lambda msg, default=True: True)
    interactive._menu_metadata("p")
    assert _meta(folder)["title"] == "Mossflower"


# --- 3. sanitize keeps real spelling ------------------------------------------------

def test_sanitize_keeps_zwnj_zwj_and_soft_hyphen():
    persian = "می\u200cخواهم"  # ZWNJ is part of the spelling
    family = "\U0001F468\u200d\U0001F469\u200d\U0001F467"  # one emoji, joined by ZWJ
    assert utils.sanitize(persian) == persian
    assert utils.sanitize(family) == family
    assert utils.sanitize("Wort\u00adtrennung") == "Wort\u00adtrennung"


def test_sanitize_still_drops_bidi_and_invisible_controls():
    for c in ("\u202e", "\u202a", "\u2066", "\u2069", "\u200e", "\u200f", "\u061c",
              "\u200b", "\u2060", "\ufeff", "\x00", "\x1b", "\x7f", "\x9b"):
        assert utils.sanitize(f"Mo{c}ss") == "Moss", repr(c)


# --- 4. api writes go through the one atomic helper ----------------------------------

def test_pdf_part_never_follows_a_planted_symlink(tmp_path, monkeypatch):
    victim = tmp_path / "victim"
    victim.write_text("precious")
    dest = tmp_path / "b.pdf"
    (tmp_path / "b.pdf.part").symlink_to(victim)

    real = httpx.Client
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"%PDF-1.4 book"))
    monkeypatch.setattr(api.httpx, "Client", lambda **kw: real(transport=transport, **kw))
    auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="com"), website_cookies={})
    ok, _ = api.fetch_companion_pdf(auth, {"asin": "B000000001", "pdf_url": "https://cdn.example.net/b.pdf"}, dest)

    assert ok and dest.read_bytes() == b"%PDF-1.4 book"
    assert victim.read_text() == "precious"
    assert not (tmp_path / "b.pdf.part").exists()


def test_chapter_cache_write_replaces_a_symlink_not_its_target(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    from stacks import config

    cache = config.chapters_cache_file()
    cache.parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim"
    victim.write_text("precious")
    cache.symlink_to(victim)
    api.save_chapters_cache({"B1": {"chapter_info": {}}})
    assert victim.read_text() == "precious"
    assert not cache.is_symlink() and json.loads(cache.read_text()) == {"B1": {"chapter_info": {}}}
