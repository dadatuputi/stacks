"""Tests for interactive.py: the menu flows."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from mutagen.mp4 import MP4

from stacks import api, auth as auth_mod, catalog, config, doctor, downloader, interactive, tagger, ui
from stacks.downloader import DownloadResult


def test_cancelling_the_encrypt_prompt_cancels_import(monkeypatch, tmp_path):
    monkeypatch.setattr(interactive, "banner", lambda: None)
    monkeypatch.setattr(interactive.console, "clear", lambda: None)
    monkeypatch.setattr(auth_mod, "status", lambda profile: {"signed_in": False, "path": "x"})
    monkeypatch.setattr(interactive, "_select", lambda *a, **k: "import")
    monkeypatch.setattr(interactive, "_text", lambda *a, **k: str(tmp_path / "auth.txt"))
    monkeypatch.setattr(interactive, "_confirm", lambda *a, **k: None)  # Ctrl-C
    monkeypatch.setattr(auth_mod, "import_file", lambda *a, **k: pytest.fail("imported after a cancel"))
    interactive.run("p")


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


class _Ask:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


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
