"""Tests for api.py: library sync, response groups, PDF and chapter fetches."""

import json
import types

import httpx
import pytest

from stacks import api, config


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


class _FakeClient:
    def __init__(self, fail_groups=(), bad_groups=(), flaky=None):
        self.fail_groups, self.bad_groups, self.flaky = set(fail_groups), set(bad_groups), dict(flaky or {})

    def get(self, path, **params):
        g = params.get("response_groups", "")
        self.calls = [*getattr(self, "calls", []), params]
        if params.get("num_results") != 1 and set(g.split(", ")) & self.bad_groups:
            from audible.exceptions import BadRequest

            raise BadRequest(httpx.Response(400), {"message": "bad group"})
        if params.get("num_results") == 1:
            if g in self.bad_groups:
                from audible.exceptions import BadRequest

                raise BadRequest(httpx.Response(400), {"message": f"bad group {g}"})
            if self.flaky.get(g, 0) > 0:
                self.flaky[g] -= 1
                raise RuntimeError("429")
            return {"items": []}
        return {"items": [{"asin": "B000000001", "title": "One"}]}


def test_damaged_cache_is_refetched_and_written_atomically(stacks_home):
    cache = config.library_cache_file()
    cache.write_text('{"items": [{"asin": "B000000001"')  # truncated by an interrupted sync
    items = api.fetch_library(_FakeClient())
    assert [i["asin"] for i in items] == ["B000000001"]
    assert json.loads(cache.read_text())["items"][0]["asin"] == "B000000001"
    assert [p.name for p in cache.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_sync_asks_for_the_fixed_groups_in_one_request(stacks_home):
    client = _FakeClient()
    api.fetch_library(client, refresh=True)
    (call,) = client.calls
    assert call["response_groups"] == ", ".join(api.LIBRARY_GROUPS)
    assert json.loads(config.library_cache_file().read_text())["response_groups"] == api.LIBRARY_GROUPS


def test_sync_asks_for_no_account_only_group():
    for group in (
        "order_details",
        "price",
        "customer_rights",
        "listening_status",
        "provided_review",
        "percent_complete",
        "is_finished",
    ):
        assert group not in api.LIBRARY_GROUPS


def test_sync_falls_back_to_probing_only_on_a_400(stacks_home):
    client = _FakeClient(bad_groups={"badge_types"})
    items = api.fetch_library(client, refresh=True)
    assert [i["asin"] for i in items] == ["B000000001"]
    full = [c for c in client.calls if c.get("num_results") != 1]
    probes = [c for c in client.calls if c.get("num_results") == 1]
    assert len(full) == 2 and len(probes) == len(api.LIBRARY_GROUPS)
    assert "badge_types" not in full[-1]["response_groups"].split(", ")
    assert "badge_types" not in json.loads(config.library_cache_file().read_text())["response_groups"]


def test_sync_error_other_than_400_is_not_probed(stacks_home):
    class Down(_FakeClient):
        def get(self, path, **params):
            self.calls = [*getattr(self, "calls", []), params]
            raise RuntimeError("503")

    client = Down()
    with pytest.raises(RuntimeError, match="503"):
        api.fetch_library(client, refresh=True)
    assert len(client.calls) == 1


def test_probe_groups_drops_only_rejected_names(stacks_home):
    client = _FakeClient(bad_groups={"nope"}, flaky={"series": 2})
    assert api.probe_groups(client, ["series", "nope", "media"]) == ["series", "media"]


def test_probe_groups_raises_on_persistent_failure(stacks_home):
    with pytest.raises(RuntimeError):
        api.probe_groups(_FakeClient(flaky={"series": 5}), ["series"])


def test_sync_fallback_warns_once_naming_the_dropped_groups(stacks_home):
    warnings = []
    api.fetch_library(_FakeClient(bad_groups={"badge_types", "reviews"}), refresh=True, warn_cb=warnings.append)
    (message,) = warnings
    assert "badge_types, reviews" in message
    assert all(g not in message for g in api.LIBRARY_GROUPS if g not in ("badge_types", "reviews"))


def test_sync_without_a_refused_group_does_not_warn(stacks_home):
    warnings = []
    api.fetch_library(_FakeClient(), refresh=True, warn_cb=warnings.append)
    assert warnings == []


def test_pdf_cookies_only_go_to_audible(tmp_path, monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get("cookie")))
        if request.url.host.endswith("audible.com"):
            return httpx.Response(403)
        return httpx.Response(200, content=b"%PDF-1.4 fake")

    real_client = httpx.Client
    monkeypatch.setattr(api.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="com"), website_cookies={"session-token": '"abc"'})
    ok, how = api.fetch_companion_pdf(
        auth, {"asin": "B000000001", "pdf_url": "https://cdn.example.net/b1.pdf"}, tmp_path / "b1.pdf"
    )

    assert ok, how
    assert seen[0] == ("www.audible.com", "session-token=abc")
    assert seen[1] == ("cdn.example.net", None)


def test_pdf_cookies_stay_off_a_public_pdf_url_on_an_audible_host(tmp_path, monkeypatch):
    # The public pdf_url can itself be on an Audible host; only the
    # companion-file request may carry the website session.
    seen = []

    def handler(request):
        seen.append((request.url.path, request.headers.get("cookie")))
        if request.url.path.startswith("/companion-file/"):
            return httpx.Response(403)
        return httpx.Response(200, content=b"%PDF-1.4 fake")

    real_client = httpx.Client
    monkeypatch.setattr(api.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    auth = types.SimpleNamespace(locale=types.SimpleNamespace(domain="com"), website_cookies={"session-token": "abc"})
    ok, how = api.fetch_companion_pdf(
        auth, {"asin": "B000000001", "pdf_url": "https://www.audible.com/pd/b1.pdf"}, tmp_path / "b1.pdf"
    )

    assert ok, how
    assert seen[0] == ("/companion-file/B000000001", "session-token=abc")
    assert seen[1] == ("/pd/b1.pdf", None)


def test_probe_groups_wraps_persistent_failure(monkeypatch):
    monkeypatch.setattr(api.time, "sleep", lambda s: None)
    client = types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("401")))
    with pytest.raises(api.ApiError, match="series"):
        api.probe_groups(client, ["series"])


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


def test_fetch_chapters_asks_audible_every_time():
    """There was a chapters.json cache that fetch_chapters read on every
    call but nothing ever wrote."""
    calls = []

    class Client:
        def get(self, path, **kw):
            calls.append((path, kw["chapter_titles_type"]))
            return {"content_metadata": {"chapter_info": {"chapters": []}}}

    for _ in range(2):
        assert api.fetch_chapters(Client(), "B000000001") == {"chapter_info": {"chapters": []}}
    assert calls == [("1.0/content/B000000001/metadata", "Flat")] * 2


def test_every_http_client_is_https_only_and_keeps_its_error_type():
    """api, downloader and tagger used to build their https-only clients by
    hand; they now share utils.https_client, each with its own error."""
    from stacks import downloader, tagger, utils

    seen = []
    transport = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200))
    for client, err in [
        (utils.https_client(api._PdfRefused, transport=transport), api._PdfRefused),
        (downloader._http_client(transport=transport), downloader.DownloadError),
        (tagger._cover_client(transport=transport), httpx.UnsupportedProtocol),
    ]:
        with client, pytest.raises(err, match=r"host example\.net"):
            client.get("http://example.net/x?sig=SECRET")
    assert seen == []
