"""Tests for interactive.py: the menu flows."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import needs_symlinks
from mutagen.mp4 import MP4

from stacks import api, auth as auth_mod, catalog, config, doctor, downloader, interactive, tagger, ui
from stacks.downloader import DownloadResult


class _Ask:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


def _answers(monkeypatch, *answers):
    """Answer the menu's questionary prompts in order; None is a Ctrl-C
    (what ``.ask()`` returns then). Running past the script fails the test."""
    queue = iter(answers)

    def prompt(*a, **k):
        try:
            return _Ask(next(queue))
        except StopIteration:
            pytest.fail(f"asked again after the script ended: {a[:1]}")

    for kind in ("text", "confirm", "select", "checkbox"):
        monkeypatch.setattr(interactive.questionary, kind, prompt)


def test_cancelling_the_encrypt_prompt_cancels_import(monkeypatch, tmp_path):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": False, "path": "x"})
    _answers(monkeypatch, "import", str(tmp_path / "auth.txt"), None)  # Ctrl-C at "Password-protect?"
    monkeypatch.setattr(auth_mod, "import_file", lambda *a, **k: pytest.fail("imported after a cancel"))
    with ui.console.capture() as cap:
        interactive.run("p")
    assert "cancelled" in cap.get()


def test_cancelling_the_sign_in_choice_signs_nothing_in(monkeypatch):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": False, "path": "x"})
    _answers(monkeypatch, None)
    monkeypatch.setattr(auth_mod, "login", lambda *a, **k: pytest.fail("logged in after a cancel"))
    monkeypatch.setattr(interactive, "_key_select", lambda *a, **k: pytest.fail("reached the main menu"))
    interactive.run("p")


def _cached(monkeypatch, tmp_path, n=1):
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [GENRE_ITEM])
    for i in range(n):
        (tmp_path / f"book{i}.m4b").write_bytes(b"x")


@pytest.mark.parametrize(
    "answers",
    [
        (None,),  # the folder prompt
        ("DIR", None),  # "Overwrite tags you've edited?"
        ("DIR", False, None),  # "Dry run first?" — must not write tags
        ("DIR", False, True, None),  # "Apply for real now?" after the dry run
    ],
)
def test_cancelling_an_enrich_prompt_writes_nothing(monkeypatch, tmp_path, answers):
    _cached(monkeypatch, tmp_path)
    runs = []
    monkeypatch.setattr(
        interactive, "_run_enrich", lambda files, items, dry_run, force=False, root=None: runs.append(dry_run)
    )
    _answers(monkeypatch, *[str(tmp_path) if a == "DIR" else a for a in answers])
    with pytest.raises(KeyboardInterrupt):
        interactive._menu_enrich(config.Settings())
    assert False not in runs  # at most the dry run happened


@pytest.mark.parametrize(
    "answers",
    [
        (None,),
        ("DIR", None),
        ("DIR", "OUT", None),  # "suggest an alias file?"
        ("DIR", "OUT", False, None),  # "Move N book(s)?"
        ("DIR", "OUT", False, True, None),  # "Copy instead of move?" — must not move
        ("DIR", "OUT", False, True, False, None),  # the --force question
    ],
)
def test_cancelling_an_organize_prompt_moves_nothing(monkeypatch, tmp_path, answers):
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [GENRE_ITEM])
    monkeypatch.setattr(
        interactive.ops, "plan_organize", lambda files, items, aliases: interactive.ops.OrganizePlan([object()], [])
    )
    monkeypatch.setattr(interactive, "render_organize_plan", lambda entries: None)
    monkeypatch.setattr(interactive.ops, "apply_organize", lambda *a, **k: pytest.fail("organized after a cancel"))
    monkeypatch.setattr(interactive.organizer, "suggest_aliases", lambda items: pytest.fail("suggested after a cancel"))
    subs = {"DIR": str(tmp_path), "OUT": str(tmp_path / "Library")}
    _answers(monkeypatch, *[subs.get(a, a) if isinstance(a, str) else a for a in answers])
    with pytest.raises(KeyboardInterrupt):
        interactive._menu_organize(config.Settings())


def test_menu_organize_stops_on_a_bad_alias_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [GENRE_ITEM])
    monkeypatch.setattr(interactive.ops, "plan_organize", lambda *a: pytest.fail("planned with a bad alias file"))
    (tmp_path / "author_aliases.json").write_text('{"a": ')
    _answers(monkeypatch, str(tmp_path), str(tmp_path / "Library"))
    interactive._menu_organize(config.Settings())
    assert "not a JSON object of author names" in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(
    "answers",
    [
        (None,),  # first search
        ("", None),  # the checkbox
        ("", ["B002V8MHS2"], None),  # "Search and add more?"
        ("", ["B002V8MHS2"], False, None),  # download folder: not the default
        ("", ["B002V8MHS2"], False, "DIR", None),  # quality
        ("", ["B002V8MHS2"], False, "DIR", "high", None),  # enrich?
        ("", ["B002V8MHS2"], False, "DIR", "high", True, True, True, None),  # "Go?"
    ],
)
def test_cancelling_a_download_prompt_downloads_nothing(monkeypatch, tmp_path, answers):
    monkeypatch.setattr(catalog, "load_cached_items", lambda: [GENRE_ITEM])
    monkeypatch.setattr(interactive, "run_downloads", lambda *a, **k: pytest.fail("downloaded after a cancel"))
    monkeypatch.setattr(interactive, "open_session", lambda *a, **k: pytest.fail("signed in after a cancel"))
    _answers(monkeypatch, *[str(tmp_path) if a == "DIR" else a for a in answers])
    with pytest.raises(KeyboardInterrupt):
        interactive._menu_download("p", config.Settings())


def test_a_cancelled_menu_flow_returns_to_the_menu(monkeypatch, tmp_path):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": True, "name": "n", "locale": "us"})
    picks = iter(["enrich", "exit"])
    monkeypatch.setattr(interactive, "_key_select", lambda *a, **k: next(picks))
    _answers(monkeypatch, None)
    with ui.console.capture() as cap:
        interactive.run("p")
    assert "cancelled" in cap.get() and next(picks, "done") == "done"


@pytest.mark.parametrize("answers", [(None,), (True, None)])
def test_cancelling_sign_out_signs_nothing_out(monkeypatch, answers):
    monkeypatch.setattr(interactive, "_key_select", lambda *a, **k: "logout")
    monkeypatch.setattr(auth_mod, "logout", lambda profile, deregister=True: (False, "kept"))
    if len(answers) == 1:
        monkeypatch.setattr(auth_mod, "logout", lambda *a, **k: pytest.fail("signed out after a cancel"))
    _answers(monkeypatch, *answers)
    with pytest.raises(KeyboardInterrupt):
        interactive._menu_account("p")


def test_cancelling_the_approval_prompt_cancels_login(monkeypatch):
    class _Cancelled:
        def unsafe_ask(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(auth_mod.questionary, "press_any_key_to_continue", lambda *a, **k: _Cancelled())
    with pytest.raises(auth_mod.AuthError, match="cancelled"):
        auth_mod._approval_callback()


def test_online_doctor_runs_without_a_spinner(monkeypatch):
    monkeypatch.setattr(interactive, "_confirm", lambda *a, **k: True)
    monkeypatch.setattr(interactive.console, "status", lambda *a, **k: pytest.fail("spinner over a prompt"))
    monkeypatch.setattr(doctor, "run_checks", lambda profile, online: [])
    monkeypatch.setattr(interactive, "render_doctor", lambda checks: None)
    interactive._menu_doctor("p")


def test_menu_run_selects_the_profile(home, monkeypatch):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"locked": True, "path": "x", "error": "e"})
    interactive.run("spouse")
    assert "profile-spouse" in str(config.library_cache_file())


needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


GENRE_ITEM = {
    "asin": "B002V8MHS2",
    "title": "Mossflower",
    "authors": [{"name": "Brian Jacques"}],
    "narrators": [{"name": "Brian Jacques"}],
    "series": [{"title": "Redwall", "sequence": "2"}],
    "release_date": "2004-10-29",
    "category_ladders": [{"ladder": [{"name": "Children's Audiobooks"}, {"name": "Fantasy"}]}],
}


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


def _ff(path, key):
    values = MP4(path).tags.get(f"----:{tagger.FF}:{key}")
    return bytes(values[0]).decode() if values else None


@needs_ffmpeg
def test_download_path_overwrites_tags_ffmpeg_copied(tmp_path, monkeypatch):
    # what ffmpeg copies from the Audible container into a fresh download
    path = _ffmpeg_book(
        tmp_path / "Brian Jacques - Mossflower.m4b", "date=2017", "genre=Audiobook", "comment=container comment"
    )

    def fake_download_many(auth, client, items, dest, *, on_task_done, **kw):
        on_task_done(downloader.DownloadResult(asin=GENRE_ITEM["asin"], title=GENRE_ITEM["title"], path=path, ok=True))

    monkeypatch.setattr(interactive.downloader, "download_many", fake_download_many)
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: None)
    interactive.run_downloads(None, None, [GENRE_ITEM], tmp_path, "high", 1, True, False, False, skip_existing=False)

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
                asin=GENRE_ITEM["asin"],
                title=GENRE_ITEM["title"],
                path=path,
                ok=True,
                error="already downloaded",
                existing=True,
            )
        )

    monkeypatch.setattr(interactive.downloader, "download_many", fake_download_many)
    monkeypatch.setattr(tagger, "_best_cover", lambda item, want: None)
    interactive.run_downloads(None, None, [GENRE_ITEM], tmp_path, "high", 1, True, False, False, skip_existing=False)

    t = MP4(path).tags
    assert t["\xa9day"] == ["1986"] and t["\xa9gen"] == ["My Shelf"]  # not forced over
    assert _ff(path, "ASIN") == GENRE_ITEM["asin"]  # still stamped where empty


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


EVIL = "Evil [/i] [bold]Book\x1b[2J\x9b31m"


def _items():
    return [
        {"asin": "B000000001", "title": "One", "authors": [{"name": "A"}]},
        {"asin": "B000000002", "title": EVIL, "authors": [{"name": EVIL}], "pdf_url": "https://x/p.pdf"},
    ]


def _no_raw_controls(out: str) -> None:
    assert "\x1b" not in out and "\x9b" not in out


def test_evil_title_neither_crashes_nor_reaches_output_raw(monkeypatch):
    def fake_many(auth, client, items, dest, on_task_done, **k):
        for i in items:
            on_task_done(
                DownloadResult(
                    asin=i["asin"], title=i["title"], path=None, ok=False, error="ffmpeg: [/red] \x1b[31mboom"
                )
            )

    monkeypatch.setattr(interactive.downloader, "download_many", fake_many)
    with ui.console.capture() as cap:
        run = interactive.run_downloads(
            None, None, _items()[1:], Path("/nowhere"), "high", 1, False, False, False, skip_existing=False
        )
    out = cap.get()
    assert len(run.results) == 1 and not run.results[0].ok and not run.ok
    _no_raw_controls(out)
    assert "[/i]" in out and "[/red]" in out and "1 failed" in out


def test_menu_catch_all_escapes_and_debug_prints_traceback(monkeypatch):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": True, "name": EVIL, "locale": "us"})
    picks = iter(["sync", "exit"])
    monkeypatch.setattr(interactive, "_key_select", lambda *a, **k: next(picks))

    def boom(profile):
        raise RuntimeError(EVIL)

    monkeypatch.setattr(interactive, "_menu_sync", boom)
    monkeypatch.setenv("STACKS_DEBUG", "1")
    with ui.console.capture() as cap:
        interactive.run("default")
    out = cap.get()
    _no_raw_controls(out)
    assert "unexpected error: Evil [/i]" in out and "Traceback" in out


@pytest.mark.parametrize("second,ok", [("pw", True), ("pX", False), (None, False)])
def test_menu_new_password_is_confirmed(monkeypatch, second, ok):
    answers = iter(["pw", second])
    monkeypatch.setattr(interactive.questionary, "password", lambda *a, **k: _Ask(next(answers)))
    if ok:
        assert interactive._new_file_password(True) == "pw"
    else:
        with pytest.raises(auth_mod.AuthError):
            interactive._new_file_password(True)
    assert interactive._new_file_password(False) is None


def test_pdf_step_reports_fetched_missing_and_failed(monkeypatch, tmp_path):
    items = [
        {"asin": "B000000001", "title": "NoPdf"},
        {"asin": "B000000002", "title": "Good", "pdf_url": "u"},
        {"asin": "B000000003", "title": "Bad", "pdf_url": "u"},
    ]

    def fake_many(auth, client, items, dest, on_task_done, **k):
        for i in items:
            on_task_done(DownloadResult(i["asin"], i["title"], tmp_path / f"{i['asin']}.m4b", True))

    monkeypatch.setattr(interactive.downloader, "download_many", fake_many)
    monkeypatch.setattr(
        api,
        "fetch_companion_pdf",
        lambda auth, item, dest: (True, "downloaded") if item["title"] == "Good" else (False, "HTTP 500"),
    )
    with ui.console.capture() as cap:
        interactive.run_downloads(None, None, items, tmp_path, "high", 1, False, False, True, skip_existing=False)
    out = " ".join(cap.get().split())
    assert "1 fetched" in out and "1 book(s) have none" in out and "1 failed" in out and "Bad: HTTP 500" in out


def test_redownload_with_organize_replaces_the_organized_copy(tmp_path, monkeypatch):
    """The fresh file used to stay loose at the download root while organize
    logged "SKIP (exists, metadata refreshed)" for the old organized copy."""
    from stacks import organizer

    entry = organizer.plan({GENRE_ITEM["asin"]: GENRE_ITEM}, {tmp_path / "x.m4b": GENRE_ITEM["asin"]}, {})[0]
    organized = tmp_path / entry.dir / entry.m4b_name
    organized.parent.mkdir(parents=True)
    organized.write_bytes(b"old")
    (organized.parent / "audible.json").write_text(json.dumps({"asin": GENRE_ITEM["asin"]}))
    # the old copy's own ASIN tag is what allows the overwrite
    monkeypatch.setattr(organizer, "tag_asin", lambda p: GENRE_ITEM["asin"] if p == organized else None)
    fresh = tmp_path / "Brian Jacques - Mossflower.m4b"

    def fake_download_many(auth, client, items, dest, *, on_task_done, force, **kw):
        assert force
        fresh.write_bytes(b"fresh")
        on_task_done(DownloadResult(asin=GENRE_ITEM["asin"], title=GENRE_ITEM["title"], path=fresh, ok=True))

    monkeypatch.setattr(interactive.downloader, "download_many", fake_download_many)
    monkeypatch.setattr(interactive, "pdf_cache_dir", lambda: tmp_path / "pdfs")
    run = interactive.run_downloads(
        None, None, [GENRE_ITEM], tmp_path, "high", 1, False, True, False, skip_existing=False
    )
    assert run.ok, run.step_failures
    assert organized.read_bytes() == b"fresh" and not fresh.exists()


@needs_ffmpeg
@needs_symlinks
def test_download_does_not_take_a_symlink_at_the_output_name_as_the_book(tmp_path, monkeypatch, capsys):
    """A link named like the book counted as "already downloaded", and the
    follow-up stamp tagged its target, a file outside the folder."""
    victim = _ffmpeg_book(tmp_path / "mine.m4b", "title=My Own Book")
    dest = tmp_path / "Downloads"
    dest.mkdir()
    (dest / "Brian Jacques - Mossflower.m4b").symlink_to(victim)
    monkeypatch.setattr(downloader, "require_ffmpeg", lambda: None)
    monkeypatch.setattr(api, "resolve_download", lambda *a, **k: pytest.fail("nothing should be fetched"))

    run = interactive.run_downloads(None, None, [GENRE_ITEM], dest, "high", 1, True, False, False)

    [r] = run.results
    assert not r.ok and not r.existing and "symlink, not followed" in r.error
    t = MP4(victim).tags
    assert t["\xa9nam"] == ["My Own Book"] and "----:com.apple.iTunes:ASIN" not in t
    assert "0/1 downloaded" in " ".join(capsys.readouterr().out.split())
