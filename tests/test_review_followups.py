import os
import stat
import time
import types

import httpx
import pytest

from stacks import api, auth as auth_mod, config, downloader, organizer


def test_plain_name_copy_of_same_book_is_not_fetched_again(tmp_path, monkeypatch):
    item = {"asin": "B000000001", "title": "Dune", "authors": [{"name": "Frank Herbert"}]}
    plain = tmp_path / "Frank Herbert - Dune.m4b"
    plain.write_bytes(b"x")
    monkeypatch.setattr(downloader, "_existing_asin", lambda p: "B000000001" if p == plain else None)
    monkeypatch.setattr(api, "resolve_download", lambda *a, **k: pytest.fail("should not download"))
    r = downloader.download_one(None, None, item, tmp_path, filename="Frank Herbert - Dune_B000000001.m4b")
    assert r.error == "already downloaded" and r.path == plain


def test_stale_scratch_is_removed_fresh_is_kept(tmp_path):
    old = tmp_path / ".stacks-old"
    new = tmp_path / ".stacks-new"
    for d in (old, new):
        d.mkdir()
        (d / "part.aaxc").write_bytes(b"x")
    past = time.time() - downloader.STALE_SCRATCH_S - 60
    os.utime(old, (past, past))
    downloader._clean_stale_scratch(tmp_path)
    assert not old.exists() and new.exists()


def test_probe_groups_wraps_persistent_failure(monkeypatch):
    monkeypatch.setattr(api.time, "sleep", lambda s: None)
    client = types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("401")))
    with pytest.raises(api.ApiError, match="series"):
        api.probe_groups(client, ["series"])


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


def test_existing_default_home_dir_is_tightened(tmp_path, monkeypatch):
    # an older stacks created ~/.stacks with the umask's mode
    home = tmp_path / ".stacks"
    home.mkdir(mode=0o755)
    os.chmod(home, 0o755)
    monkeypatch.delenv("STACKS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert config.home_dir() == home
    assert stat.S_IMODE(os.stat(home).st_mode) == 0o700


def test_auth_file_is_created_private(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    modes = []

    class FakeAuth:
        def to_file(self, dest, password=None, encryption=False):
            dest.write_text("{}")
            modes.append(stat.S_IMODE(os.stat(dest).st_mode))

    auth_mod._save(FakeAuth(), config.auth_file("p"), None)
    assert modes == [0o600]  # private at creation, not only after chmod


def test_import_refuses_to_replace_existing_login(tmp_path, monkeypatch):
    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    config.auth_file("p").write_text("{}")
    src = tmp_path / "auth.txt"
    src.write_text("{}")
    with pytest.raises(auth_mod.AuthError, match="logout"):
        auth_mod.import_file(src, "p")


def test_pdf_cookies_not_forwarded_on_cross_host_redirect(tmp_path, monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get("cookie")))
        if request.url.host == "www.audible.co.uk":
            return httpx.Response(302, headers={"location": "https://files.example.net/x.pdf"})
        return httpx.Response(200, content=b"%PDF-1.4")

    real = httpx.Client
    monkeypatch.setattr(api.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="co.uk"), website_cookies={"at-main": "t"})
    ok, _ = api.fetch_companion_pdf(
        auth, {"asin": "B000000001", "pdf_url": "https://cdn.example.net/b.pdf"}, tmp_path / "b.pdf"
    )
    assert ok
    assert seen == [("www.audible.co.uk", "at-main=t"), ("files.example.net", None)]


def test_download_refuses_ambiguous_exact_titles(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from stacks import catalog, cli

    monkeypatch.setenv("STACKS_HOME", str(tmp_path / "h"))
    items = [
        {"asin": "B1", "title": "Dune", "authors": [{"name": "A"}]},
        {"asin": "B2", "title": "Dune", "authors": [{"name": "A"}]},
    ]
    monkeypatch.setattr(catalog, "load_cached_items", lambda: items)
    monkeypatch.setattr(cli, "open_session", lambda profile: pytest.fail("should not reach a download"))
    result = CliRunner().invoke(cli.app, ["download", "dune", "--out", str(tmp_path / "o")])
    assert result.exit_code == 1
    assert "no single exact one" in result.output and "B1" in result.output and "B2" in result.output
