import shutil
import subprocess
import threading
import types

import httpx
import pytest
from mutagen.mp4 import MP4

from stacks import api, audit, auth as auth_mod, config, downloader, organizer, tagger
from stacks.tagger import FF

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def test_ctrl_c_drops_the_queue(tmp_path, monkeypatch):
    started = []
    gate = threading.Event()

    def fake_one(auth, client, item, dest_dir, cancel=None, **kw):
        started.append(item["asin"])
        if item["asin"] == "B0":
            return downloader.DownloadResult(item["asin"], "t", None, True)
        gate.wait(2)  # a book still in flight
        return downloader.DownloadResult(item["asin"], "t", None, False, "cancelled" if cancel.is_set() else None)

    monkeypatch.setattr(downloader, "require_ffmpeg", lambda: None)
    monkeypatch.setattr(downloader, "download_one", fake_one)
    items = [{"asin": f"B{i}", "title": f"T{i}"} for i in range(50)]

    def on_done(result):
        gate.set()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        downloader.download_many(None, None, items, tmp_path, workers=2, on_task_done=on_done)
    assert len(started) <= 3  # the rest of the 50 never started


def test_stream_stops_when_cancelled(tmp_path):
    ev = threading.Event()
    ev.set()
    with pytest.raises(downloader.DownloadError, match="cancelled"):
        downloader._stream_to_file("https://x.invalid/a", tmp_path / "a", cancel=ev)


def test_audit_finds_books_in_an_organized_library(tmp_path, monkeypatch):
    for p in [tmp_path / "A" / "A - One" / "A - One.m4b", tmp_path / "flat.m4b", tmp_path / ".stacks-x" / "p.m4b"]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    monkeypatch.setattr(audit, "inspect", lambda p: {"file": p.name})
    assert sorted(r["file"] for r in audit.audit_dir(tmp_path)) == ["A - One.m4b", "flat.m4b"]


def test_logout_keeps_file_when_it_cannot_be_opened(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    config.auth_file("p").write_text("{}")
    monkeypatch.setattr(auth_mod, "load", lambda profile: (_ for _ in ()).throw(ValueError("bad password")))
    removed, note = auth_mod.logout("p")
    assert removed is False and "kept it" in note
    assert config.auth_file("p").exists()
    monkeypatch.setattr(auth_mod, "load", lambda profile: (_ for _ in ()).throw(OSError("truncated file")))
    assert auth_mod.logout("p")[0] is False  # any unreadable file is kept, not just a bad password
    removed, _ = auth_mod.logout("p", deregister=False)
    assert removed and not config.auth_file("p").exists()


@needs_ffmpeg
def test_leaving_a_series_clears_its_atoms(tmp_path):
    book = tmp_path / "b.m4b"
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
            "-f",
            "mp4",
            str(book),
        ],
        check=True,
    )
    item = {
        "asin": "B1",
        "title": "T",
        "subtitle": "Sub",
        "authors": [{"name": "A"}],
        "series": [{"title": "Foo", "sequence": "3"}],
    }
    opts = tagger.TagOptions(covers=False)
    tagger.stamp(book, item, opts)
    t = MP4(book).tags
    assert t["trkn"] == [(3, 0)] and f"----:{FF}:SERIES" in t and f"----:{FF}:SUBTITLE" in t

    changed = tagger.stamp(book, dict(item, series=[], subtitle=None), opts)
    t = MP4(book).tags
    for key in ("trkn", "\xa9grp", f"----:{FF}:SERIES", f"----:{FF}:SERIES-PART"):
        assert key not in t, key
    # the subtitle is not a series atom: without --force it may be the user's
    assert f"----:{FF}:SUBTITLE" in t
    assert "-subtitle" in tagger.stamp(
        book, dict(item, series=[], subtitle=None), tagger.TagOptions(covers=False, force=True)
    )
    assert f"----:{FF}:SUBTITLE" not in MP4(book).tags
    assert "-tracknum" in changed and "-series" in changed
    assert tagger.stamp(book, dict(item, series=[], subtitle=None), opts) == []


def test_place_is_atomic_and_leaves_no_part(tmp_path, monkeypatch):
    src = tmp_path / "src.m4b"
    src.write_bytes(b"book")
    dest = tmp_path / "out" / "Book.m4b"
    dest.parent.mkdir()

    # cross-drive: rename fails, the copy is interrupted part way
    monkeypatch.setattr(organizer.os, "rename", lambda a, b: (_ for _ in ()).throw(OSError(18, "EXDEV")))

    from stacks import utils

    real_copy = utils.shutil.copyfileobj

    def broken_copy(a, b, *args):
        b.write(b"bo")
        raise KeyboardInterrupt

    monkeypatch.setattr(utils.shutil, "copyfileobj", broken_copy)
    with pytest.raises(KeyboardInterrupt):
        organizer._place(src, dest, copy=False)
    assert not dest.exists() and src.exists()  # a rerun will place it properly
    assert not dest.with_name("Book.m4b.part").exists()  # the partial copy is cleaned up

    monkeypatch.setattr(utils.shutil, "copyfileobj", real_copy)
    organizer._place(src, dest, copy=False)  # cross-drive path completes
    assert dest.read_bytes() == b"book" and not src.exists()
    assert not dest.with_name("Book.m4b.part").exists()

    monkeypatch.undo()
    src.write_bytes(b"two")
    dest2 = dest.with_name("Two.m4b")
    organizer._place(src, dest2, copy=False)  # same drive: plain rename
    assert dest2.read_bytes() == b"two" and not src.exists()
    organizer._place(dest2, dest2.with_name("Copy.m4b"), copy=True)
    assert dest2.exists() and dest2.with_name("Copy.m4b").read_bytes() == b"two"


def test_download_uses_settings_defaults_and_expands_home(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from stacks import catalog, cli, interactive

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    config.settings_file().write_text(
        '{"download_dir": "~/Books", "workers": 1, "quality": "normal", '
        '"auto_organize": true, "auto_enrich": false, "fetch_pdfs": false}'
    )
    monkeypatch.setattr(
        catalog, "load_cached_items", lambda: [{"asin": "B1", "title": "One", "authors": [{"name": "A"}]}]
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
    result = CliRunner().invoke(cli.app, ["download", "B1"])
    assert result.exit_code == 0, result.output
    _, _, _, dest, quality, workers, enrich, organize, pdfs = got["args"]
    assert dest == home / "Books" and dest.is_dir()
    assert (quality, workers, enrich, organize, pdfs) == ("normal", 1, False, True, False)


def test_cookies_are_not_sent_over_plain_http(tmp_path, monkeypatch):
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("cookie")))
        if request.url.scheme == "https" and "companion-file" in request.url.path:
            return httpx.Response(302, headers={"location": "http://www.audible.com/legacy.pdf"})
        return httpx.Response(200, content=b"%PDF-1.4")

    real = httpx.Client
    monkeypatch.setattr(api.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="com"), website_cookies={"session-token": "s"})
    ok, _ = api.fetch_companion_pdf(
        auth, {"asin": "B000000001", "pdf_url": "https://cdn.example.net/b.pdf"}, tmp_path / "b.pdf"
    )
    assert ok
    assert seen[0][1] == "session-token=s"
    # the cleartext redirect is refused before it is sent; the public https copy is used
    assert seen[1] == ("https://cdn.example.net/b.pdf", None)
    assert len(seen) == 2
