import httpx
import pytest
from conftest import png_bytes
from mutagen.mp4 import MP4Cover

from stacks import tagger


def _client(handler):
    return tagger._cover_client(transport=httpx.MockTransport(handler))


def _png(width=10):
    return png_bytes(width)


@pytest.mark.parametrize(
    "url",
    ["http://m.media-amazon.com/x.png", "file:///etc/passwd", "ftp://example.com/x.png", "data:image/png;base64,AAAA"],
)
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
    with (
        _client(lambda r: httpx.Response(200, headers={"Content-Length": "5000"}, content=b"")) as c,
        pytest.raises(ValueError),
    ):
        tagger._fetch(c, "https://m.media-amazon.com/x.png")


def test_best_cover_skips_refused_candidates(monkeypatch):
    def handler(request):
        return httpx.Response(200, content=_png(500))

    real = tagger._cover_client
    monkeypatch.setattr(tagger, "_cover_client", lambda: real(transport=httpx.MockTransport(handler)))
    item = {"product_images": {"2400": "http://insecure.example/a.png", "500": "https://ok.example/b.png"}}
    _data, dims = tagger._best_cover(item, 2400)
    assert dims == (500, 500, MP4Cover.FORMAT_PNG)


def test_best_cover_keeps_the_largest_candidate(monkeypatch):
    # the keys Audible advertises need not match what is served
    sizes = {"/small.png": 500, "/big.png": 300, "/mid.png": 1000}

    def handler(request):
        return httpx.Response(200, content=_png(sizes[request.url.path]))

    real = tagger._cover_client
    monkeypatch.setattr(tagger, "_cover_client", lambda: real(transport=httpx.MockTransport(handler)))
    item = {
        "product_images": {
            "500": "https://ok.example/small.png",
            "1000": "https://ok.example/big.png",
            "700": "https://ok.example/mid.png",
        }
    }
    data, dims = tagger._best_cover(item, 2400)
    assert dims == (1000, 1000, MP4Cover.FORMAT_PNG) and data == _png(1000)


def test_image_info_reads_jpeg_and_png_and_refuses_the_rest():
    from io import BytesIO

    from PIL import Image

    jpeg = BytesIO()
    Image.new("RGB", (40, 30)).save(jpeg, "JPEG")
    assert tagger._image_info(jpeg.getvalue()) == (40, 30, MP4Cover.FORMAT_JPEG)
    assert tagger._image_info(png_bytes(12)) == (12, 12, MP4Cover.FORMAT_PNG)
    gif = BytesIO()
    Image.new("L", (5, 5)).save(gif, "GIF")
    for bad in (gif.getvalue(), b"", b"<html>not an image</html>", png_bytes(12)[:20]):
        assert tagger._image_info(bad) is None


def test_image_info_reads_an_mpo_as_jpeg():
    # Pillow reports a JPEG with a multi-picture segment (phone cameras write
    # them) as "MPO"; it is still a JPEG to an MP4 player.
    from io import BytesIO

    from PIL import Image

    mpo = BytesIO()
    Image.new("RGB", (40, 30)).save(mpo, "MPO", save_all=True, append_images=[Image.new("RGB", (40, 30))])
    with Image.open(BytesIO(mpo.getvalue())) as img:
        assert img.format == "MPO"
    assert tagger._image_info(mpo.getvalue()) == (40, 30, MP4Cover.FORMAT_JPEG)


def test_image_info_refuses_a_decompression_bomb_header():
    # A PNG whose header claims far more pixels than Pillow's default limit.
    import struct
    import zlib

    w = h = 50_000
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    chunk = b"IHDR" + ihdr
    data = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + chunk + struct.pack(">I", zlib.crc32(chunk))
    assert tagger._image_info(data) is None
