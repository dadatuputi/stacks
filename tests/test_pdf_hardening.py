import types

import httpx

from stacks import api

ASIN = "B000000001"
AUTH = types.SimpleNamespace(locale=types.SimpleNamespace(domain="com"), website_cookies=None)


def _install(monkeypatch, handler):
    seen = []

    def wrapped(request):
        seen.append(str(request.url))
        return handler(request)

    real = httpx.Client
    monkeypatch.setattr(api.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(wrapped), **kw))
    return seen


def _fetch(tmp_path, url="https://cdn.example.net/b.pdf?Signature=SECRETSIG"):
    return api.fetch_companion_pdf(AUTH, {"asin": ASIN, "pdf_url": url}, tmp_path / "b.pdf")


def test_plain_http_pdf_url_is_refused(tmp_path, monkeypatch):
    seen = _install(monkeypatch, lambda r: httpx.Response(200, content=b"%PDF-1.4"))
    ok, why = _fetch(tmp_path, "http://cdn.example.net/b.pdf")
    assert not ok and "non-https" in why and seen == []


def test_redirect_to_plain_http_is_refused_before_sending(tmp_path, monkeypatch):
    def handler(r):
        if r.url.scheme == "https":
            return httpx.Response(302, headers={"location": "http://cdn.example.net/plain.pdf"})
        return httpx.Response(200, content=b"%PDF-1.4")
    seen = _install(monkeypatch, handler)
    ok, why = _fetch(tmp_path)
    assert not ok and "non-https" in why
    assert all(u.startswith("https://") for u in seen)
    assert not (tmp_path / "b.pdf").exists()


def test_non_pdf_is_refused_and_part_file_removed(tmp_path, monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(200, content=b"<html>login</html>"))
    ok, why = _fetch(tmp_path)
    assert not ok and "wasn't a PDF" in why
    assert list(tmp_path.iterdir()) == []


def test_tiny_non_pdf_is_refused(tmp_path, monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(200, content=b"%P"))
    ok, why = _fetch(tmp_path)
    assert not ok and "wasn't a PDF" in why


def test_oversize_pdf_is_refused_by_declared_length(tmp_path, monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(200, headers={"content-length": str(api.PDF_MAX_BYTES + 1)},
                                                   stream=httpx.ByteStream(b"%PDF-")))
    ok, why = _fetch(tmp_path)
    assert not ok and "larger than" in why
    assert list(tmp_path.iterdir()) == []


def test_oversize_pdf_is_refused_while_streaming(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "PDF_MAX_BYTES", 100_000)
    _install(monkeypatch, lambda r: httpx.Response(200, stream=httpx.ByteStream(b"%PDF-" + b"x" * 200_000)))
    ok, why = _fetch(tmp_path)
    assert not ok and "larger than" in why
    assert list(tmp_path.iterdir()) == []


def test_pdf_is_streamed_to_disk(tmp_path, monkeypatch):
    body = b"%PDF-1.7\n" + bytes(range(256)) * 1000
    _install(monkeypatch, lambda r: httpx.Response(200, stream=httpx.ByteStream(body)))
    ok, how = _fetch(tmp_path)
    assert ok, how
    assert (tmp_path / "b.pdf").read_bytes() == body
    assert not (tmp_path / "b.pdf.part").exists()


def test_http_error_text_omits_the_signed_query(tmp_path, monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(403))
    ok, why = _fetch(tmp_path)
    assert not ok and "403" in why and "cdn.example.net" in why
    assert "SECRETSIG" not in why


def test_transport_error_text_omits_the_signed_query(tmp_path, monkeypatch):
    def handler(r):
        raise httpx.ConnectError(f"failed {r.url}", request=r)
    _install(monkeypatch, handler)
    ok, why = _fetch(tmp_path)
    assert not ok and "ConnectError" in why and "SECRETSIG" not in why


def test_malformed_pdf_url_is_a_clean_failure(tmp_path, monkeypatch):
    seen = _install(monkeypatch, lambda r: httpx.Response(200, content=b"%PDF-1.4"))
    ok, why = _fetch(tmp_path, "https://[::1/b.pdf?Signature=SECRETSIG")
    assert not ok and why == "bad PDF URL" and seen == []
    assert not (tmp_path / "b.pdf").exists()
