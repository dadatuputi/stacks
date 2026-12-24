import httpx
import pytest

from stacks import tagger


def _client(handler):
    return tagger._cover_client(transport=httpx.MockTransport(handler))


def _png(width=10):
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + width.to_bytes(4, "big") + width.to_bytes(4, "big") + b"\x00" * 16


@pytest.mark.parametrize("url", ["http://m.media-amazon.com/x.png", "file:///etc/passwd",
                                 "ftp://example.com/x.png", "data:image/png;base64,AAAA"])
def test_cover_fetch_refuses_non_https(url):
    seen = []
    with _client(lambda r: seen.append(r) or httpx.Response(200, content=_png())) as c:
        with pytest.raises((httpx.UnsupportedProtocol, httpx.InvalidURL)):
            tagger._fetch(c, url)
    assert seen == []


def test_cover_fetch_refuses_a_redirect_to_http():
    def handler(request):
        if request.url.scheme == "https":
            return httpx.Response(302, headers={"Location": "http://evil.example/x.png"})
        raise AssertionError("followed a redirect to http")

    with _client(handler) as c, pytest.raises(httpx.UnsupportedProtocol):
        tagger._fetch(c, "https://m.media-amazon.com/x.png")


def test_cover_fetch_follows_https_redirects_and_sends_the_browser_ua():
    def handler(request):
        if request.url.path == "/old.png":
            return httpx.Response(301, headers={"Location": "https://cdn.example/new.png"})
        assert request.headers["User-Agent"] == tagger.BROWSER_UA
        return httpx.Response(200, content=_png(), headers={"Content-Type": "image/png; charset=binary"})

    with _client(handler) as c:
        data = tagger._fetch(c, "https://m.media-amazon.com/old.png")
    assert data == _png()


def test_cover_fetch_caps_the_body(monkeypatch):
    monkeypatch.setattr(tagger, "COVER_MAX_BYTES", 1000)

    def chunks():
        for _ in range(100):
            yield b"x" * 100

    with _client(lambda r: httpx.Response(200, content=chunks())) as c, pytest.raises(ValueError):
        tagger._fetch(c, "https://m.media-amazon.com/x.png")
    with _client(lambda r: httpx.Response(200, headers={"Content-Length": "5000"}, content=b"")) as c, \
            pytest.raises(ValueError):
        tagger._fetch(c, "https://m.media-amazon.com/x.png")


def test_best_cover_skips_refused_candidates(monkeypatch):
    def handler(request):
        return httpx.Response(200, content=_png(500))

    real = tagger._cover_client
    monkeypatch.setattr(tagger, "_cover_client", lambda: real(transport=httpx.MockTransport(handler)))
    item = {"product_images": {"2400": "http://insecure.example/a.png", "500": "https://ok.example/b.png"}}
    data, dims = tagger._best_cover(item, 2400)
    assert dims == (500, 500)


def test_best_cover_keeps_the_largest_candidate(monkeypatch):
    # the keys Audible advertises need not match what is served
    sizes = {"/small.png": 500, "/big.png": 300, "/mid.png": 1000}

    def handler(request):
        return httpx.Response(200, content=_png(sizes[request.url.path]))

    real = tagger._cover_client
    monkeypatch.setattr(tagger, "_cover_client", lambda: real(transport=httpx.MockTransport(handler)))
    item = {"product_images": {"500": "https://ok.example/small.png", "1000": "https://ok.example/big.png",
                               "700": "https://ok.example/mid.png"}}
    data, dims = tagger._best_cover(item, 2400)
    assert dims == (1000, 1000) and data == _png(1000)
